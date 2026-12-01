"""The ``create`` review loop on a pseudo-terminal (issue #35; Create order, steps 3 to 5).

Each test runs the real command (``python -m ticket_create create ...``) in a child on a pseudo-
terminal against the fake ``ticketctl``. A ``y`` that the screen accepts goes on to the write
(issue #37, ``tests/test_create_write.py``): these tests script ``create --yes`` and see
"approved" as exit 0 and a write call; every other answer makes no write call. Every exit is
checked for the same hygiene: the lease is released, the work directory is gone and the terminal
modes the screen turned off are back on.
"""

from __future__ import annotations

import re
import shlex
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from ticket_create import drafts
from ticket_create.create import Review
from ticket_create.drafts import DraftWarning
from ticket_create.screen_state import ScreenState
from ticket_create.state import open_store

from .create_support import BODY, D0, HASH1, HASH2, KEY0, PLAN_SCHEMA, Env, plan_doc
from .pty_session import ENTER, PtySession, ScreenTimeout
from .support import load_sample

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]
SESSION_TIMEOUT = 30.0  # a wait is for the screen, not the clock: a loaded machine starts slowly
READY = "Create this ticket? [y/N]"
LONG_BODY = "\n".join(f"body line {i:02d}" for i in range(60))
CUT_PROMPT = "item(s) are cut. v shows them in full, e edits, anything else cancels:"
BLOCKED_PROMPT = "Cannot create (see above)."


def editor(*words: str) -> str:
    return " ".join(shlex.quote(w) for w in (sys.executable, "-I", CHILD, "editor", *words))


def start(
    pty: Pty, env: Env, *args: str, rows: int = 24, cols: int = 80, draft: str = D0[:12]
) -> PtySession:
    argv = [sys.executable, "-m", "ticket_create", *env.argv(*args, draft=draft)]
    return pty(argv, rows=rows, cols=cols, env=env.env, timeout=SESSION_TIMEOUT)


def clean(env: Env, s: PtySession, *, wrote: bool = False) -> None:
    """Hygiene of every exit: no lease, no work directory, terminal restored, and no write call
    unless the human approved (``wrote``: exactly one)."""
    with open_store(env.env) as store:
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 0
    assert list((env.state_home / "ticket-create" / "tmp").iterdir()) == []
    assert len([call for call in env.calls() if "--yes" in call]) == (1 if wrote else 0)
    assert s.emulator.autowrap and not s.emulator.bracketed_paste and s.emulator.cursor_visible


def viewer_page(text: str) -> str | None:
    """The header of the viewer page shown (``cut item N of K, page P of Q``) once its last row
    (the question) is on the screen, else None."""
    match = re.search(r"cut item \d+ of \d+, page \d+ of \d+", text)
    asked = "Enter for the next page" in text or "Enter or q returns" in text
    return match.group(0) if match and asked else None


def page_through(s: PtySession) -> None:
    """Press Enter on every page of the viewer until the screen is drawn again."""
    s.wait_for(lambda e: viewer_page(e.text()) is not None)  # keys typed earlier are dropped
    for _ in range(30):
        before = viewer_page(s.screen)
        if before is None:
            return
        s.send(ENTER)
        s.wait_for(
            lambda e, before=before: (
                viewer_page(e.text()) != before
                and (viewer_page(e.text()) is not None or READY in e.text())
            )
        )
    raise AssertionError(f"the viewer did not end\n{s.dump()}")


def drawn(s: PtySession, text: str) -> None:
    """Wait for ``text`` on a redrawn screen and for its closed prompt: a key typed before the
    prompt is written would be dropped (the reader flushes typed-ahead input)."""
    s.wait_for(lambda e: text in e.text() and READY in e.text())


def back_on_screen(s: PtySession, gone: str) -> None:
    """Wait until ``gone`` is no longer shown and the ready screen is."""
    s.wait_for(lambda e: gone not in e.text() and READY in e.text())


def ready_screen(pty: Pty, env: Env, *args: str) -> PtySession:
    s = start(pty, env, *args)
    s.wait_for(READY)
    return s


# --- ready: the screen and every answer -------------------------------------------------------


def test_the_ready_screen_shows_the_items_the_facts_and_the_closed_prompt(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed(notes="Some notes", ticket_labels=("alpha",), fields={"Points": "3"})
    env.plan()
    s = ready_screen(pty, env)
    screen = s.screen
    for want in (
        "title: Stored title",
        "body: Stored body",
        "notes: Some notes",
        "field Points: 3",
        "labels: alpha",
        "site: main",
        "project: PROJ",
        'type: "Task"',
        "labels: 1",
        "fields: 1",
        "origin: interactive",
        f"plan: {HASH1}",
        'title: "Stored title" (12 chars)',
        READY,
    ):
        assert want in screen, want
    # the last row before the prompt is a fact row
    lines = [line for line in s.lines if line.strip()]
    assert lines[-1].startswith(READY) and lines[-2].startswith("title:")
    s.line("n")
    assert s.wait_exit() == 20


@pytest.mark.parametrize("typed", ["y", "yes", "Y", "YES", "  yes  "])
def test_yes_is_approved_and_writes_once(pty: Pty, tmp_path: Path, typed: str) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    env.write_ok()
    s = ready_screen(pty, env)
    s.line(typed)
    assert s.wait_exit() == 0
    assert "DEMO-4" in s.screen
    clean(env, s, wrote=True)
    assert env.row().status == "created" and len(env.row().attempts) == 1


@pytest.mark.parametrize("typed", ["n", "N", "", "q", "x", "edit", "yy", "accept", "v", "ｙ", "y;"])
def test_every_other_answer_declines_with_exit_20(pty: Pty, tmp_path: Path, typed: str) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.line(typed)
    assert s.wait_exit() == 20
    assert "declined" in s.screen
    clean(env, s)
    assert env.row().overrides == () and env.row().status == "ready"


def test_eof_declines(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.eof()
    assert s.wait_exit() == 20
    clean(env, s)


def test_a_paste_declines_even_when_it_reads_y(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.paste("y")
    s.send(ENTER)
    assert s.wait_exit() == 20
    clean(env, s)


def test_input_after_the_answer_line_declines(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.send("y\nextra\n")
    assert s.wait_exit() == 20
    clean(env, s)


def test_ctrl_c_at_the_prompt_is_exit_130_and_changes_nothing(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.interrupt()
    assert s.wait_exit() == 130
    clean(env, s)
    assert env.row().status == "ready"


@pytest.mark.parametrize(("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 129)])
def test_sigterm_and_sighup_at_the_prompt_end_the_call_cleanly(
    pty: Pty, tmp_path: Path, sig: int, code: int
) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    s.send_signal(sig)
    assert s.wait_exit() == code
    clean(env, s)


def test_a_lease_is_held_while_the_prompt_is_open_and_released_after(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env)
    with open_store(env.env) as store:
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 1
    s.line("n")
    assert s.wait_exit() == 20
    clean(env, s)


def test_the_plan_is_made_once_per_round_with_the_human_actor(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(pty, env, "--actor", "human:alice")
    s.line("n")
    assert s.wait_exit() == 20
    assert len(env.plan_calls()) == 1
    assert "--actor=human:alice" in env.plan_calls()[0]
    assert "--dedupe-key=" + KEY0 in env.plan_calls()[0]


# --- the overrides are saved once the prompt was reached --------------------------------------


def test_an_override_given_by_a_declined_call_is_saved(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = ready_screen(
        pty, env, "--type", "Bug", "--ticket-label", "a", "--set", "Points=3", "--parent", "PROJ-2"
    )
    assert "overridden: type, parent, labels, fields" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.type, row.parent, row.ticket_labels, row.fields) == (
        "Bug", "PROJ-2", ("a",), {"Points": "3"},
    )  # fmt: skip
    assert row.overrides == ("type", "parent", "labels", "fields")
    assert row.status == "ready" and row.attempts == () and row.generation == 0
    clean(env, s)


def test_an_override_is_not_saved_when_the_prompt_was_never_reached(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(12, "unavailable")
    s = start(pty, env, "--type", "Bug")
    assert s.wait_exit() == 12
    assert env.row().type == "Task" and env.row().overrides == ()
    clean(env, s)


def test_an_override_given_by_an_approved_call_is_saved_too(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    env.write_ok()
    s = ready_screen(pty, env, "--type", "Bug")
    s.line("y")
    assert s.wait_exit() == 0
    assert env.row().type == "Bug" and env.row().overrides == ("type",)
    clean(env, s, wrote=True)


def test_a_scope_override_after_an_attempt_exits_20_before_the_screen(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed()
    from ticket_create import transitions

    with open_store(env.env) as store:
        transitions.apply(
            store.conn, D0, "T10", check_lease=transitions.NO_LEASE, plan_sha256="a" * 64
        )
    s = start(pty, env, "--project", "OTHER")
    assert s.wait_exit() == 20
    assert "attempt_recorded" in s.screen or "frozen" in s.screen
    assert env.calls() == [] and env.row().project == "PROJ"
    clean(env, s)


def test_a_fixed_field_the_artifact_changed_is_a_suggestion_adopted_with_create_type(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed()
    with open_store(env.env) as store:
        drafts.update_draft(
            store.conn, D0, {"warnings": (DraftWarning("fixed_field_changed", "type", "Bug"),)}
        )
    env.plan(times=2)
    s = ready_screen(pty, env)
    assert "suggested type: Bug" in s.screen and "fixed_field_changed 1" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    assert env.row().type == "Task"  # the fixed value is kept
    s = ready_screen(pty, env, "--type", "Bug")
    assert "suggested type" not in s.screen and "overridden: type" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    assert env.row().type == "Bug"
    assert "--type=Bug" in env.plan_calls()[1]


# --- cut items and the viewer -----------------------------------------------------------------


def long_env(tmp_path: Path) -> Env:
    env = Env(tmp_path)
    env.seed(body_md=LONG_BODY, notes="\n".join(f"note {i}" for i in range(30)))
    env.plan(plan_doc(description=LONG_BODY), times=None)
    env.write_ok()
    return env


def test_a_cut_item_refuses_y_and_shows_the_cut_prompt(pty: Pty, tmp_path: Path) -> None:
    env = long_env(tmp_path)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    assert "[... " in s.screen and "more characters; sha256" in s.screen
    s.line("y")
    assert s.wait_exit() == 20
    clean(env, s)


def test_v_shows_every_cut_item_and_y_is_offered_after_the_last_page(
    pty: Pty, tmp_path: Path
) -> None:
    env = long_env(tmp_path)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    s.wait_for("cut item 1 of 2, page 1 of")
    page_through(s)  # every cut item was shown: the normal prompt
    s.line("y")
    assert s.wait_exit() == 0
    assert "DEMO-4" in s.screen
    clean(env, s, wrote=True)


def test_q_in_the_viewer_before_the_last_page_leaves_the_item_unseen(
    pty: Pty, tmp_path: Path
) -> None:
    env = long_env(tmp_path)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    s.wait_for("page 1 of")
    s.line("q")
    s.wait_for(CUT_PROMPT)  # drawn again with the same cut prompt
    s.line("y")
    assert s.wait_exit() == 20
    clean(env, s)


def test_a_resize_after_viewing_drops_the_next_y(pty: Pty, tmp_path: Path) -> None:
    env = long_env(tmp_path)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    page_through(s)
    s.resize(30, 90)
    s.line("y")  # typed against a stale size: sends nothing, the screen is drawn again
    s.wait_for("item(s) are cut")  # `seen` was cleared by the resize
    s.line("y")
    assert s.wait_exit() == 20
    clean(env, s)


def to_last_page(s: PtySession) -> None:
    """Press Enter on the viewer until its last page of its last cut item is on the screen."""
    pattern = r"cut item (\d+) of (\d+), page (\d+) of (\d+)"

    def header(text: str) -> tuple[str, ...] | None:
        match = re.search(pattern, text)
        return match.groups() if match and viewer_page(text) is not None else None

    s.wait_for(lambda e: header(e.text()) is not None)
    for _ in range(60):
        got = header(s.screen)
        assert got is not None
        if got[0] == got[1] and got[2] == got[3]:
            return
        s.send(ENTER)
        s.wait_for(lambda e, got=got: header(e.text()) not in (None, got))
    raise AssertionError(f"the viewer never reached its last page\n{s.dump()}")


def test_a_resize_on_the_last_page_of_the_viewer_clears_what_was_seen(
    pty: Pty, tmp_path: Path
) -> None:
    """The size read before the draw (not only the one read after the answer) drops ``seen``."""
    env = long_env(tmp_path)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    to_last_page(s)
    s.resize(24, 70)  # while the last page is shown: the item then counts as seen
    s.send(ENTER)
    # at 70 columns the cut prompt wraps, so only its first words are looked for
    s.wait_for(
        lambda e: (
            viewer_page(e.text()) is None and ("item(s) are cut" in e.text() or READY in e.text())
        )
    )
    assert "item(s) are cut" in s.screen and READY not in s.screen  # nothing counts as seen
    s.line("y")
    assert s.wait_exit() == 20
    clean(env, s)


def test_input_typed_before_the_screen_is_drawn_never_answers_it(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.scenario.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json=plan_doc(),
        schema=PLAN_SCHEMA,
        delay=2.0,  # the plan call is recorded first and then takes 2 s: the terminal is open
    )
    s = start(pty, env)
    deadline = time.monotonic() + 20
    while not env.plan_calls():  # the call is recorded: the terminal is open, no screen yet
        assert time.monotonic() < deadline, "the plan call was never made"
        time.sleep(0.02)
    s.send("y\n")  # typed ahead: nothing has asked a question yet
    s.wait_for(READY)  # written after the reader flushed what was typed ahead
    with pytest.raises(ScreenTimeout):  # a stale y that was kept would end the call now
        s.wait_exit(timeout=1.0)
    s.line("n")
    assert s.wait_exit() == 20
    clean(env, s)


def test_e_clears_the_set_of_shown_items(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("exit", "1"))  # an editor that fails: the draft is unchanged
    env.seed(body_md=LONG_BODY)
    env.plan(plan_doc(description=LONG_BODY), times=None)
    s = start(pty, env)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    page_through(s)
    s.line("e")
    s.wait_for("Press Enter to go back")
    s.send(ENTER)
    s.wait_for(lambda e: "edit abandoned" not in e.text() and CUT_PROMPT in e.text())
    # shown items are forgotten
    s.line("n")
    assert s.wait_exit() == 20
    clean(env, s)


# --- blocked and already_created --------------------------------------------------------------


def test_a_blocked_screen_offers_only_e_and_stops_with_22(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(22, "invalid_request", reason="empty_body", message="body is empty\x1b[2J")
    s = start(pty, env)
    s.wait_for(BLOCKED_PROMPT)
    assert "reason: body is empty" in s.screen and "press e to edit the body" in s.screen
    s.line("y")  # y is not offered
    assert s.wait_exit() == 22
    clean(env, s)


def test_a_blocked_screen_saves_the_overrides_too(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(22, "invalid_request", reason="missing_required_fields",
             details={"required_fields": [{"name": "C", "kind": "option"}]})  # fmt: skip
    s = start(pty, env, "--type", "Bug")
    s.wait_for(BLOCKED_PROMPT)
    s.line("n")
    assert s.wait_exit() == 22
    assert env.row().type == "Bug"
    clean(env, s)


def test_e_on_a_blocked_screen_fixes_it_and_plans_again(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("write", "Fixed title\\n\\nFixed body"))
    env.seed()
    env.fail(22, "invalid_request", reason="empty_body")
    env.plan(plan_doc(description="Fixed body", sha256=HASH2))
    s = start(pty, env)
    s.wait_for(BLOCKED_PROMPT)
    s.line("e")
    s.wait_for(READY)
    assert f"plan: {HASH2}" in s.screen and "Fixed title" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.title, row.body_md, row.overrides) == (
        "Fixed title",
        "Fixed body",
        ("title", "body"),
    )
    assert len(env.plan_calls()) == 2
    clean(env, s)


def test_already_created_with_a_known_key_offers_accept_only(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan(plan_doc(steps=False, match="PROJ-7", description=BODY))
    env.scenario.add(
        "ticketctl",
        match=["get", "PROJ-7"],
        stdout_json={
            "errors": [],
            "tickets": [
                {
                    **load_sample("ticketctl", "get-fields")["tickets"][0],
                    "key": "PROJ-7",
                    "title": "Existing one",
                    "type": {"name": "Bug", "subtask": False},
                }  # fmt: skip
            ],
        },
        schema="ticketctl/cli/get.json",
        times=None,
    )
    s = start(pty, env)
    s.wait_for("already exists (PROJ-7)")
    assert "existing ticket: Bug: Existing one" in s.screen
    s.line("y")  # y is not accepted here
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.status, row.created_key, row.attempts) == ("ready", None, ())
    clean(env, s)


def test_typed_accept_records_the_existing_ticket(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan(plan_doc(steps=False, match="PROJ-7", description=BODY))
    env.scenario.add(
        "ticketctl",
        match=["get", "PROJ-7"],
        stdout_json={
            "errors": [],
            "tickets": [{**load_sample("ticketctl", "get-fields")["tickets"][0], "key": "PROJ-7"}],
        },
        schema="ticketctl/cli/get.json",
        times=None,
    )
    s = start(pty, env)
    s.wait_for("Type accept to record it")
    s.line("accept")
    assert s.wait_exit() == 0
    row = env.row()
    assert (row.status, row.created_key) == ("created", "PROJ-7")
    clean(env, s)


def test_already_created_with_no_known_key_offers_e_only(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.scenario.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json={"error": {**_exists(), "details": {"existing_id": "10042"}}},
        schema="ticketctl/cli/error.json",
        exit=20,
    )
    s = start(pty, env)
    s.wait_for("its key is not known.")
    s.line("accept")  # not offered
    assert s.wait_exit() == 20
    clean(env, s)


def _exists() -> dict[str, object]:
    return {
        "code": "already_exists",
        "message": "a ticket with this dedupe key exists",
        "reason": "already_exists",
        "retryable": False,
        "retry_after_s": None,
        "outcome_unknown": False,
        "site": "main",
        "key": None,
    }


# --- e: the editor ----------------------------------------------------------------------------


def test_e_saves_the_edit_lists_it_in_overrides_and_plans_again(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("write", "New title\\n\\nNew body"))
    env.seed()
    env.plan(plan_doc(sha256=HASH1))
    env.plan(plan_doc(description="New body", sha256=HASH2))
    s = ready_screen(pty, env)
    assert f"plan: {HASH1}" in s.screen
    s.line("e")
    drawn(s, f"plan: {HASH2}")  # a changed plan returns to the screen with the new hash
    assert "title: New title" in s.screen and "body: New body" in s.screen
    assert "overridden: title, body" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.title, row.body_md, row.overrides) == ("New title", "New body", ("title", "body"))
    # the dry-run runs again with the same key and the new files
    first, second = env.plan_calls()
    assert [a for a in second if a.startswith("--dedupe-key")] == ["--dedupe-key=" + KEY0]
    assert [a for a in first if a.startswith("--title-file")] != [
        a for a in second if a.startswith("--title-file")
    ]
    clean(env, s)


def test_the_edit_of_a_ready_draft_then_yes_is_approved(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("write", "New title\\n\\nNew body"))
    env.seed()
    env.plan(plan_doc(sha256=HASH1))
    env.plan(plan_doc(description="New body", sha256=HASH2))
    env.write_ok()
    s = ready_screen(pty, env)
    s.line("e")
    drawn(s, f"plan: {HASH2}")
    s.line("y")
    assert s.wait_exit() == 0
    assert "DEMO-4" in s.screen
    clean(env, s, wrote=True)


def test_a_flag_override_and_an_edit_in_one_call_are_listed_in_order(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path, editor=editor("write", "New title\\n\\nNew body"))
    env.seed()
    env.plan(plan_doc(sha256=HASH1))
    env.plan(plan_doc(description="New body", sha256=HASH2))
    s = start(pty, env, "--type", "Bug")
    s.wait_for(READY)
    s.line("e")
    drawn(s, f"plan: {HASH2}")
    assert "overridden: type, title, body" in s.screen
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.type, row.title, row.body_md) == ("Bug", "New title", "New body")
    assert row.overrides == ("type", "title", "body")
    first, second = env.plan_calls()
    assert "--type=Bug" in first and "--type=Bug" in second
    clean(env, s)


@pytest.mark.parametrize(
    "mode",
    [("exit", "3"), ("truncate",), ("spaces",), ("symlink",), ("fifo",), ("longtitle",),
     ("ctrltitle",), ("badutf8",), ("bom",), ("delete",), ("die",)],
)  # fmt: skip
def test_an_editor_abort_keeps_the_draft_and_returns_to_the_screen(
    pty: Pty, tmp_path: Path, mode: tuple[str, ...]
) -> None:
    env = Env(tmp_path, editor=editor(*mode))
    env.seed()
    env.plan(times=None)
    s = ready_screen(pty, env)
    s.expect_unhandled = True  # the "die" editor leaves odd terminal modes behind
    s.line("e")
    s.wait_for("Press Enter to go back")
    assert "edit abandoned" in s.screen
    assert "<U+" not in s.screen  # no control character is shown as a marker
    s.send(ENTER)
    back_on_screen(s, "edit abandoned")
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert (row.title, row.body_md, row.overrides) == ("Stored title", BODY, ())
    assert len(env.plan_calls()) == 1  # nothing changed: no new plan
    clean(env, s)


def test_an_unchanged_edit_is_no_override_and_no_new_plan(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("write", f"Stored title\\n\\n{BODY}"))
    env.seed()
    env.plan(times=None)
    s = ready_screen(pty, env)
    s.line("e")
    s.wait_for("Press Enter to go back")
    assert "nothing changed" in s.screen
    s.send(ENTER)
    back_on_screen(s, "nothing changed")
    s.line("n")
    assert s.wait_exit() == 20
    assert env.row().overrides == () and len(env.plan_calls()) == 1
    clean(env, s)


def test_a_title_edit_searches_for_duplicates_again_and_a_body_edit_does_not(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path, duplicates=True, editor=editor("write", "Another title\\n\\nStored body"))
    env.seed()
    env.plan(times=None)
    env.scenario.add(
        "ticketctl",
        match=["search"],
        stdout_json=load_sample("ticketctl", "search-basic"),
        schema="ticketctl/cli/search.json",
        times=None,
    )
    s = ready_screen(pty, env)
    assert "possible duplicates: DEMO-1" in s.screen
    s.line("e")
    drawn(s, "title: Another title")
    s.line("n")
    assert s.wait_exit() == 20
    assert len([c for c in env.calls() if c[0] == "search"]) == 2  # title changed: searched again
    clean(env, s)


def test_a_body_edit_does_not_search_again(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, duplicates=True, editor=editor("write", "Stored title\\n\\nOther body"))
    env.seed()
    env.plan(times=None)
    env.scenario.add(
        "ticketctl",
        match=["search"],
        stdout_json=load_sample("ticketctl", "search-basic"),
        schema="ticketctl/cli/search.json",
        times=None,
    )
    s = ready_screen(pty, env)
    s.line("e")
    drawn(s, "overridden: body")
    s.line("n")
    assert s.wait_exit() == 20
    assert len([c for c in env.calls() if c[0] == "search"]) == 1
    clean(env, s)


def test_ctrl_c_in_the_editor_never_leaves_files_behind(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("wait-line"))
    env.seed()
    env.plan(times=None)
    s = ready_screen(pty, env)
    s.line("e")
    s.wait_for("editing")
    s.send_signal(signal.SIGTERM)
    assert s.wait_exit() == 143
    clean(env, s)


# --- the terminal too narrow or too small, --again, the dedupe key ----------------------------


def test_a_terminal_too_narrow_offers_only_e_and_never_y(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    s = start(pty, env, cols=39)
    s.wait_for("e edits, anything else cancels:")
    assert "terminal too narrow: 40 columns needed" in s.screen
    s.line("y")
    assert s.wait_exit() == 20
    clean(env, s)


def test_a_terminal_too_small_offers_only_e_and_never_y(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed(notes="\n".join(f"n{i}" for i in range(10)))
    env.plan()
    s = start(pty, env, rows=12)
    s.wait_for("e edits, anything else cancels:")
    assert "terminal too small" in s.screen
    s.line("yes")
    assert s.wait_exit() == 20
    clean(env, s)


def test_again_plans_the_next_generation_and_a_decline_changes_nothing(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path)
    env.seed(
        status="created", created_key="PROJ-1", created_url="https://tracker.example.test/PROJ-1"
    )
    env.plan(plan_doc(key=f"{KEY0}:1"))
    s = ready_screen(pty, env, "--again")
    assert "--dedupe-key=" + KEY0 + ":1" in env.plan_calls()[0]
    s.line("n")
    assert s.wait_exit() == 20
    row = env.row()
    assert row.generation == 0 and row.created_key == "PROJ-1" and row.status == "created"
    clean(env, s)


def test_the_key_never_changes_with_an_edit(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path, editor=editor("write", "New title\\n\\nNew body"))
    env.seed(type="Task")
    env.plan(plan_doc(), times=None)
    s = ready_screen(pty, env, "--type", "Bug", "--set", "Points=3")
    s.line("e")
    drawn(s, "title: New title")
    s.line("n")
    assert s.wait_exit() == 20
    keys = {a for call in env.plan_calls() for a in call if a.startswith("--dedupe-key")}
    assert keys == {"--dedupe-key=" + KEY0}
    clean(env, s)


# --- the Lower tool exits of a plan call, at the loop level ----------------------------------

BLOCKED_ROWS = [
    (22, "invalid_request", "missing_required_fields", "pass --set NAME=VALUE for each required"),
    (22, "invalid_request", "invalid_value", None),
    (22, "invalid_request", "body_too_large", "press e to edit the body"),
    (22, "invalid_request", "empty_body", "press e to edit the body"),
    (22, "invalid_request", "node_not_allowed", "press e to edit the body"),
    (22, "invalid_request", "secret_in_body", "press e to edit the body"),
    (22, "invalid_request", "unknown_field", "remove or rename the field with --set NAME="),
    (10, "not_found", None, None),
    (2, "usage", "invalid_combination", "remove or rename the field with --set NAME="),
    (21, "ambiguous_field", None, "remove or rename the field with --set NAME="),
]


@pytest.mark.parametrize(("exit", "code", "reason", "hint"), BLOCKED_ROWS)
def test_every_blocked_row_of_the_lower_exits_table_is_the_blocked_screen(
    pty: Pty, tmp_path: Path, exit: int, code: str, reason: str | None, hint: str | None
) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(exit, code, reason=reason, message="provider says no")
    s = start(pty, env)
    s.wait_for(BLOCKED_PROMPT)
    assert "reason: provider says no" in s.screen
    if hint is not None:
        assert hint in s.screen
    s.line("y")  # nothing but e is offered
    assert s.wait_exit() == 22
    clean(env, s)


@pytest.mark.parametrize("code", ["ambiguous_site", "ambiguous_board", "ambiguous_sprint"])
def test_an_ambiguity_is_not_a_screen_but_exit_21(pty: Pty, tmp_path: Path, code: str) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(21, code, details={"candidates": ["one", "two"]})
    s = start(pty, env)
    assert s.wait_exit() == 21
    assert "READY" not in s.screen and READY not in s.screen
    clean(env, s)


@pytest.mark.parametrize("code", ["unavailable", "rate_limited", "forbidden", "auth_required"])
def test_a_failed_plan_call_is_exit_12_with_no_screen_and_nothing_saved(
    pty: Pty, tmp_path: Path, code: str
) -> None:
    env = Env(tmp_path)
    env.seed()
    env.fail(12, code)
    s = start(pty, env, "--type", "Bug")
    assert s.wait_exit() == 12
    assert env.row().type == "Task"
    clean(env, s)


def test_e_on_an_already_created_screen_without_a_key_edits_and_plans_again(
    pty: Pty, tmp_path: Path
) -> None:
    env = Env(tmp_path, editor=editor("write", "Other title\\n\\nOther body"))
    env.seed()
    env.scenario.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json={"error": {**_exists(), "details": {"existing_id": "10042"}}},
        schema="ticketctl/cli/error.json",
        exit=20,
    )
    env.plan(plan_doc(description="Other body", sha256=HASH2))
    s = start(pty, env)
    s.wait_for("its key is not known.")
    s.line("e")
    drawn(s, f"plan: {HASH2}")
    s.line("n")
    assert s.wait_exit() == 20
    clean(env, s)


# --- the human is the only authority ----------------------------------------------------------


def test_a_y_on_stdin_with_no_terminal_is_exit_13_and_nothing_runs(tmp_path: Path) -> None:
    from ticket_create import gateway

    env = Env(tmp_path)
    env.seed()
    env.plan()
    done = gateway.run(
        [sys.executable, "-m", "ticket_create", *env.argv()],
        env=env.env,
        stdin="y\ny\ny\n",
        timeout=60,
    )
    assert done.returncode == 13
    assert env.calls() == []
    assert env.row().overrides == ()


def test_a_y_in_the_environment_or_argv_never_answers(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    env.env["TICKET_CREATE_ANSWER"] = "y"
    s = start(pty, env, "--decision-id", "y")
    s.wait_for(READY)  # still waiting for the human
    s.line("n")
    assert s.wait_exit() == 20


def test_a_second_create_on_a_draft_with_an_open_prompt_is_locked(pty: Pty, tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.seed()
    env.plan()
    first = ready_screen(pty, env)
    second = start(pty, env)
    assert second.wait_exit() == 12
    assert "in use" in second.screen
    first.line("n")
    assert first.wait_exit() == 20
    clean(env, first)


def test_the_result_file_holds_the_document_of_a_declined_call(pty: Pty, tmp_path: Path) -> None:
    import json as jsonlib

    env = Env(tmp_path)
    env.seed()
    env.plan()
    target = tmp_path / "result.json"
    s = ready_screen(pty, env, "--result-file", str(target))
    s.line("n")
    assert s.wait_exit() == 20
    doc = jsonlib.loads(target.read_text())
    from .test_create_round import assert_create_doc

    assert_create_doc(doc)
    assert doc["dry_run"] is False and doc["plan"]["state"] == "ready"
    assert doc["error"]["code"] == "refused" and doc["error"]["reason"] == "declined"
    assert doc["plan"]["plan_sha256"] == HASH1


# --- the answers a screen offers ----------------------------------------------------------------


def _screen_state(state: str, existing_key: str | None) -> ScreenState:
    return ScreenState(
        state=state,  # type: ignore[arg-type]
        existing_key=existing_key,
        blocked=None,
        reason_code=None,
        hint=None,
        provider_text="",
        warnings=(),
        warning_counts=(),
        earlier_attempts=None,
        prompt="",
        decline_exit=20,
    )


@pytest.mark.parametrize(
    ("state", "key", "offered"),
    [
        ("already_created", "PROJ-7", ("accept",)),
        ("already_created", None, ("e",)),
        ("ready", None, ("y", "yes", "v", "e")),
    ],
)
def test_every_cut_item_seen_offers_y_only_on_a_ready_screen(
    state: str, key: str | None, offered: tuple[str, ...]
) -> None:
    """Whatever ``seen`` holds, an ``already_created`` screen never offers ``y`` or ``yes``."""
    planned = SimpleNamespace(screen=_screen_state(state, key))
    got = Review._offered(None, planned, 2, True, False)  # type: ignore[arg-type]
    assert got == offered
    if state == "ready":  # a refused (too small) screen offers only e
        assert Review._offered(None, planned, 2, True, True) == ("e",)  # type: ignore[arg-type]
