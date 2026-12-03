"""``draft`` with the placement ``window`` (issue #47), end to end against the fakes.

The window run goes through the gateway like a headless one, so the fake agent-spawn answers it
for real. No test here has a terminal: ``draft.stdio_is_terminal`` is false and ``draft.open_tty``
fails the test if anything asks for it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_draft import Harness, Interactive, Result, assert_clean
from tests.test_session import ERROR_SCHEMA, envelope
from ticket_create import draft, drafts

LOWER_TEXT = "SECRET-lower-text <b>sudo apt install tmux</b>"
PREFETCH_OFF = "prefetch:\n  sprints: false\n  epics: false\n"


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    box = Harness(tmp_path, monkeypatch)

    def no_terminal() -> Any:
        raise AssertionError("a window draft must not open the terminal")

    monkeypatch.setattr(draft, "open_tty", no_terminal)
    return box


def ready(h: Harness) -> None:
    h.form()
    h.search()
    h.teardown()
    h.done(h.artifact())


def window(h: Harness, *argv: str, **kw: Any) -> Result:
    return h.draft("--placement", "window", "--idea", "Add the thing", *argv, **kw)


def seed_of(h: Harness) -> drafts.Seed:
    row = h.row()
    assert row is not None
    return row.seed


# --- the run ----------------------------------------------------------------------------------


def test_a_window_draft_needs_no_terminal_and_reaches_ready(h: Harness) -> None:
    ready(h)
    r = window(h)
    assert r.code == 0, r.out
    assert r.doc is not None
    h.validate(r.doc)
    assert (r.doc["draft"]["status"], r.doc["draft"]["origin"]) == ("ready", "interactive")
    assert r.doc["session"]["outcome"] == "done"
    (argv,) = h.launches()
    assert argv[argv.index("--mode") + 1] == "interactive"
    assert argv[argv.index("--placement") + 1] == "window"
    assert "--wait" in argv and "--term-placement" not in argv and "--no-implicit-done" not in argv
    assert seed_of(h).placement == "window" and seed_of(h).term_placement is None
    assert_clean(h)


def test_the_term_placement_reaches_the_launch_and_the_stored_seed(h: Harness) -> None:
    ready(h)
    r = window(h, "--term-placement", "side")
    assert r.code == 0, r.out
    (argv,) = h.launches()
    assert argv[argv.index("--term-placement") + 1] == "side"
    assert (seed_of(h).placement, seed_of(h).term_placement) == ("window", "side")


def test_the_config_keys_set_the_placement_and_the_flag_wins(h: Harness) -> None:
    ready(h)
    r = h.draft("--idea", "x", config="placement: window\nterm_placement: side\n")
    assert r.code == 0, r.out
    (argv,) = h.launches()
    assert argv[argv.index("--placement") + 1] == "window"
    assert argv[argv.index("--term-placement") + 1] == "side"
    assert (seed_of(h).placement, seed_of(h).term_placement) == ("window", "side")


def test_the_flag_here_beats_a_configured_window_and_needs_the_terminal(h: Harness) -> None:
    r = h.draft("--placement", "here", "--idea", "x", config="placement: window\n")
    assert (r.code, r.error["code"], r.error["reason"]) == (2, "usage", "no_terminal")
    assert h.launches() == [] and h.ids() == []


def test_the_default_is_here_whatever_the_term_placement_in_config(h: Harness) -> None:
    r = h.draft("--idea", "x", config="term_placement: side\n")
    assert (r.code, r.error["reason"]) == (2, "no_terminal")  # placement here: a terminal is needed


def test_a_headless_draft_ignores_the_configured_placement(h: Harness) -> None:
    h.teardown()
    h.done(h.artifact())
    h.form()
    h.search()
    r = h.headless(config="placement: window\nterm_placement: side\n")
    assert r.code == 0, r.out
    (argv,) = h.launches()
    assert "--placement" not in argv and "--term-placement" not in argv
    assert seed_of(h).placement == "here"  # a headless run has no window


def test_the_actor_is_human_only_when_a_human_is_present(h: Harness) -> None:
    ready(h)
    assert window(h, tty=True).code == 0
    assert h.launches()[0][h.launches()[0].index("--actor") + 1].startswith("human:")


def test_a_window_draft_with_no_human_present_runs_as_auto_ticket_create(h: Harness) -> None:
    ready(h)
    assert window(h, tty=False).code == 0
    (argv,) = h.launches()
    assert argv[argv.index("--actor") + 1] == "auto:ticket-create"


def test_an_explicit_actor_is_passed_as_given(h: Harness) -> None:
    ready(h)
    assert window(h, "--actor", "auto:bot", tty=True).code == 0
    (argv,) = h.launches()
    assert argv[argv.index("--actor") + 1] == "auto:bot"


def test_no_offer_is_made_without_a_human_and_the_draft_stays_ready(h: Harness) -> None:
    ready(h)
    r = window(h, json_out=False, tty=False)
    assert r.code == 0, r.out
    assert "Review and create now?" not in r.out + r.err
    row = h.row()
    assert row is not None and row.status == "ready"


# --- the flags ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags",
    [
        ("--placement", "window"),
        ("--placement", "here"),
        ("--term-placement", "side"),
    ],
)
def test_a_placement_flag_with_a_headless_draft_is_an_invalid_combination(
    h: Harness, flags: tuple[str, ...]
) -> None:
    r = h.headless(*flags)
    assert (r.code, r.error["code"], r.error["reason"]) == (2, "usage", "invalid_combination")
    assert h.launches() == [] and h.ids() == []


def test_a_term_placement_with_the_placement_here_is_an_invalid_combination(h: Harness) -> None:
    r = h.draft("--idea", "x", "--term-placement", "side")
    assert (r.code, r.error["reason"]) == (2, "invalid_combination")
    assert h.launches() == [] and h.ids() == []


@pytest.mark.parametrize("bad", ["-x", "--evil", "a b", "a/b", "x" * 65, "", "$(id)"])
def test_a_term_placement_that_fails_its_grammar_is_invalid_argument(h: Harness, bad: str) -> None:
    r = window(h, "--term-placement", bad)
    assert (r.code, r.error["reason"]) == (2, "invalid_argument")
    assert h.launches() == [] and h.ids() == []


def test_the_placement_choices_are_here_and_window(h: Harness) -> None:
    r = h.draft("--placement", "tab", "--idea", "x")
    assert (r.code, r.error["reason"]) == (2, "invalid_argument")


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("placement: tab\n", "placement"),
        ("placement: [window]\n", "placement"),
        ("term_placement: --evil\n", "term_placement"),
        ("term_placement: ''\n", "term_placement"),
        ("term_placement: 7\n", "term_placement"),
        ("repos:\n  host.example/g/p:\n    placement: window\n", "repos"),
    ],
)
def test_an_invalid_placement_in_config_is_invalid_config(h: Harness, text: str, key: str) -> None:
    r = h.draft("--idea", "x", config=text)
    assert (r.code, r.error["reason"]) == (2, "invalid_config")
    assert key in r.error["message"]
    assert h.launches() == []


# --- dry run ------------------------------------------------------------------------------------


def test_the_dry_run_plan_shows_the_window_and_looks_for_no_tmux(h: Harness) -> None:
    r = h.draft("--idea", "x", "--placement", "window", "--term-placement", "side", "--dry-run",
                config=PREFETCH_OFF)  # fmt: skip
    assert r.code == 0, r.out
    assert r.doc is not None
    h.validate(r.doc)
    session = r.doc["plan"]["session"]
    assert (session["placement"], session["term_placement"]) == ("window", "side")
    assert r.doc["plan"]["kind_check"]["ok"] is True
    assert r.doc["draft"]["origin"] == "interactive"
    (kind,) = h.kind_checks()
    assert kind[kind.index("--mode") + 1] == "headless" and "--placement" not in kind
    assert h.launches() == [] and h.ids() == []
    assert_clean(h)


def test_the_dry_run_plan_of_a_here_draft_has_no_term_placement(h: Harness) -> None:
    r = h.draft("--idea", "x", "--dry-run", config=PREFETCH_OFF)
    assert r.code == 0 and r.doc is not None
    h.validate(r.doc)
    session = r.doc["plan"]["session"]
    assert (session["placement"], session["term_placement"]) == ("here", None)


def test_the_dry_run_plan_of_a_headless_draft_has_no_placement(h: Harness) -> None:
    r = h.headless("--dry-run", config=PREFETCH_OFF)
    assert r.code == 0 and r.doc is not None
    h.validate(r.doc)
    session = r.doc["plan"]["session"]
    assert (session["placement"], session["term_placement"]) == (None, None)


# --- failures ------------------------------------------------------------------------------------


TERMCTL_ROWS = [
    (12, "failed", {"lower_code": "tmux_missing"}),
    (12, "tool_missing", {}),
    (2, "usage", {"lower_code": "not_supported"}),
]


def termctl_envelope(code: str, extra: dict[str, Any]) -> dict[str, Any]:
    return envelope(
        code, tool="termctl", message=LOWER_TEXT,
        lower_error={"code": "x", "message": LOWER_TEXT}, **extra,
    )  # fmt: skip


def fail_dry_run(h: Harness, match: list[str], exit_code: int, doc: dict[str, Any]) -> None:
    """Script the dry-run call (the kind check) to fail, ahead of the harness's passing one."""
    h.sc.add("agent-spawn", match=match, exit=exit_code, stdout_json=doc, schema=ERROR_SCHEMA,
             times=None, first=True)  # fmt: skip


@pytest.mark.parametrize(("exit_code", "code", "extra"), TERMCTL_ROWS)
def test_a_window_that_cannot_be_opened_is_one_fixed_error_and_the_row_is_gone(
    h: Harness, exit_code: int, code: str, extra: dict[str, Any]
) -> None:
    h.form()
    h.search()
    h.sc.add(
        "agent-spawn", match=["launch"], forbid=["--dry-run"], exit=exit_code,
        stdout_json=termctl_envelope(code, extra), schema=ERROR_SCHEMA,
    )  # fmt: skip
    r = window(h)
    assert (r.code, r.error["code"]) == (12, "lower_failed"), r.out
    assert r.error["details"] == {"tool": "termctl"}
    assert "--placement here" in r.error["message"] and "--mode headless" in r.error["message"]
    assert "SECRET" not in r.out + r.err
    assert h.ids() == []
    assert_clean(h)


@pytest.mark.parametrize(("exit_code", "code", "extra"), TERMCTL_ROWS)
def test_a_window_the_kind_check_cannot_open_is_the_same_fixed_error(
    h: Harness, exit_code: int, code: str, extra: dict[str, Any]
) -> None:
    """The real path runs the kind check with the window spec, and agent-spawn's window
    preflight answers there (not only at the launch)."""
    h.form()
    h.search()
    fail_dry_run(h, ["launch", "--dry-run"], exit_code, termctl_envelope(code, extra))
    r = window(h)
    assert (r.code, r.error["code"]) == (12, "lower_failed"), r.out
    assert r.error["details"] == {"tool": "termctl"}
    assert "--placement here" in r.error["message"] and "SECRET" not in r.out + r.err
    (kind,) = h.kind_checks()
    assert kind[kind.index("--placement") + 1] == "window"
    assert h.launches() == [] and h.ids() == []
    assert_clean(h)


def test_a_window_launch_failing_with_agent_spawn_as_the_tool_stays_an_ordinary_error(
    h: Harness,
) -> None:
    h.form()
    h.search()
    h.sc.add(
        "agent-spawn", match=["launch"], forbid=["--dry-run"], exit=12,
        stdout_json=envelope("failed", tool="agent-spawn", message=LOWER_TEXT),
        schema=ERROR_SCHEMA,
    )  # fmt: skip
    r = window(h)
    assert (r.code, r.error["code"]) == (12, "lower_failed"), r.out
    assert r.error["details"]["tool"] == "agent-spawn"
    assert "--placement here" not in r.error["message"]
    assert "agent-spawn did not start the session (exit 12)" in r.error["message"]
    assert r.error["details"]["lower_error"]["code"] == "failed"
    assert h.ids() == []


def test_an_explicit_human_actor_without_a_terminal_gets_no_offer(h: Harness) -> None:
    ready(h)
    r = window(h, "--actor", "human:x", json_out=False, tty=False)
    assert r.code == 0, r.out
    assert "Review and create now?" not in r.out + r.err
    row = h.row()
    assert row is not None and row.status == "ready"


def test_a_term_placement_in_config_is_not_used_by_the_placement_here(h: Harness) -> None:
    config = PREFETCH_OFF + "placement: here\nterm_placement: side\n"
    term = Interactive(h)  # a real here draft runs on the caller's terminal
    try:
        term.doc = h.done_doc(h.artifact())
        h.teardown()
        r = h.draft("--idea", "x", "--timeout", "30s", config=config, tty=True)
        assert r.code == 0, r.out
        assert term.argv[term.argv.index("--placement") + 1] == "here"
        assert "--term-placement" not in term.argv
        assert seed_of(h).term_placement is None
    finally:
        term.close()
