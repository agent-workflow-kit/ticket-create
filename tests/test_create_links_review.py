"""Round 1 review fixes of the link step (issue #50): partial exits of a link-only run, the
T23/T24 edges, the shared re-read budget and the tests the review found missing.

Everything runs through the real command against the fake ``ticketctl`` as in ``test_create_links``
(whose helpers it reuses); the human's answers come from a patched ``read_answer`` or ``ask``.
"""

# ruff: noqa: F811 - the fixtures of test_create_links are imported and used by name
from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest

from ticket_create import audit, links
from ticket_create.drafts import Link
from ticket_create.errors import CliError
from ticket_create.finish import CreateCall
from ticket_create.lease import Lease
from ticket_create.terminal import SignalExit, Tty

from .create_support import KEY0, Env, plan_doc
from .support import load_sample
from .test_create_finish import audit_records, hook_payloads, lease_count  # noqa: F401
from .test_create_links import (  # noqa: F401 - fixtures
    BLOCKS,
    ERR_SCHEMA,
    KEY,
    LINK_SCHEMA,
    PROBE,
    RELATES,
    env,
    escalating_write,
    failed_draft,
    link_calls,
    link_writes,
    make_env,
    pty_tty,
    replace_step,
    script_get,
    script_plan,
    script_write_fail,
    script_write_ok,
    steps,
    yes,
)
from .test_create_write import answer_ok, go
from .test_ticketctl_client import envelope

URL = "https://tracker.example.test/browse/DEMO-4"
SIGNALS = [(signal.SIGINT, 130), (signal.SIGHUP, 129), (signal.SIGTERM, 143)]


@pytest.fixture
def out(tmp_path: Path) -> Path:
    d = tmp_path / "probe"
    d.mkdir()
    return d


def answers(monkeypatch: pytest.MonkeyPatch, *texts: str) -> list[str]:
    """The link-only screen's and the override question's answers, in order."""
    asked: list[str] = []
    queue = list(texts)

    def read(tty: Any, question: str) -> str | None:
        asked.append(question)
        return queue.pop(0) if queue else None

    monkeypatch.setattr("ticket_create.sprint.read_answer", read)
    return asked


def unchanged(e: Env, other: str, *, times: int | None = 1) -> None:
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--dry-run", f"--other={other}"],
        stdout_json=load_sample("ticketctl", "link-add-unchanged-dry-run"),
        schema=LINK_SCHEMA,
        times=times,
    )


def stored(*pairs: tuple[Link, str]) -> tuple[Link, ...]:
    return tuple(replace_step(link, step) for link, step in pairs)


def error_of(out: str) -> dict[str, Any]:
    return json.loads(out)["error"]


# --- R1: a link-only run that fails before its edit is saved ------------------------------------


def edit_draft(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    """``[PROJ-2 failed, PROJ-1 done]`` stored; ``--link`` makes it ``[PROJ-1 done, PROJ-9]``."""
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=stored((RELATES, "failed"), (BLOCKS, "done")),
        status="links_failed",
        created_key=KEY,
        created_url=URL,
    )
    script_get(e, "PROJ-9")
    script_plan(e, "PROJ-9", kind="Clones", direction="inward")
    script_write_ok(e, "PROJ-9")
    return e


def test_a_link_only_audit_failure_keeps_the_done_link_done(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = edit_draft(tmp_path, pty_tty, monkeypatch)
    yes(monkeypatch)

    def refuse(self: CreateCall, *a: Any, **kw: Any) -> Any:
        raise audit.AuditWriteError("audit.jsonl", "disk full")

    monkeypatch.setattr(CreateCall, "open_write", refuse)
    before = e.row()
    code, _, _ = go(e, "--json", "--link", "Clones:inward:PROJ-9")
    assert code == 1
    assert link_writes(e) == []
    after = e.row()
    assert after.links == before.links and after.status == "links_failed"  # no flipped link
    assert steps(e) == ["failed", "done"]


def test_a_lease_stale_in_a_link_only_run_closes_the_record_unsent(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_ok(e, "PROJ-2")
    yes(monkeypatch)
    arm_stale_lease(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 12 and error_of(out)["code"] == "unavailable"
    assert link_writes(e) == []  # nothing was sent
    [closed] = [
        r for r in audit_records(e) if r["action"] == "link_add" and r["phase"] == "outcome"
    ]
    assert closed["result"] == {"outcome": "failed", "code": "not_sent"}
    assert lease_count(e) == 0


def arm_stale_lease(monkeypatch: pytest.MonkeyPatch, *, then: Any = None) -> None:
    """The lease freshness check of the link write (and only that one) finds a stale lease."""
    real_fresh = Lease.check_fresh
    real_before = links._before_send  # pyright: ignore[reportPrivateUsage]

    def stale(self: Lease) -> None:
        raise RuntimeError("the lease is stale")

    def before(s: Any, hook: Any) -> Any:
        if then is not None:
            then()
        monkeypatch.setattr(Lease, "check_fresh", stale)
        try:
            return real_before(s, hook)
        finally:
            monkeypatch.setattr(Lease, "check_fresh", real_fresh)

    monkeypatch.setattr(links, "_before_send", before)


def test_a_failing_edit_save_before_a_write_sends_nothing_and_records_nothing(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = edit_draft(tmp_path, pty_tty, monkeypatch)
    yes(monkeypatch)

    def refuse(s: Any, new: Any) -> None:
        raise CliError("unavailable", "the draft could not be updated", reason="locked")

    monkeypatch.setattr(links, "_save_edit", refuse)
    before = e.row()
    code, out, _ = go(e, "--json", "--link", "Clones:inward:PROJ-9")
    assert code == 12 and error_of(out)["code"] == "unavailable"
    assert link_writes(e) == []
    assert e.row().links == before.links and e.row().status == "links_failed"
    # The design opens the `attempted` record before the T23 edit, so one record exists; it is
    # closed as not sent and no link is recorded against the old list.
    records = [r for r in audit_records(e) if r["action"] == "link_add"]
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    assert records[1]["result"] == {"outcome": "failed", "code": "not_sent"}


# --- R2, R3, R4: --again on a links_failed draft -----------------------------------------------


def accept_env(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: str = "links_failed",
    **kw: Any,
) -> Env:
    from ticket_create.create import AcceptChosen, Review

    held = stored((BLOCKS, "done"), (RELATES, "failed"))
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=held,
        status=status,
        created_key=KEY,
        created_url=URL,
        generation=0,
        plan=plan_doc(steps=False, match="PROJ-7", description="Stored body", key=f"{KEY0}:1"),
        **kw,
    )
    script_get(e, "PROJ-7")

    def interactive(self: Review, tty: Tty) -> AcceptChosen:
        planned = self.plan()
        self.save_overrides()
        return AcceptChosen(planned, self.actor, self.again)

    monkeypatch.setattr(Review, "interactive", interactive)
    return e


def test_accept_again_with_an_empty_link_flag_on_links_failed_clears_the_links(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = accept_env(tmp_path, pty_tty, monkeypatch)
    code, out, err = go(e, "--json", "--again", "--link", "")
    assert code == 0, (out, err)
    row = e.row()
    assert row.generation == 1 and row.created_key == "PROJ-7" and row.status == "created"
    assert row.links == ()
    assert link_calls(e) == []


def test_again_with_a_field_edit_on_a_links_failed_draft_takes_t24_not_internal(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.create import Cancelled, Review

    e = failed_draft(tmp_path, pty_tty, monkeypatch, plan=plan_doc(key=f"{KEY0}:1"))

    def decline(self: Review, tty: Tty) -> Cancelled:
        planned = self.plan()
        self.save_overrides()
        return Cancelled(planned)

    monkeypatch.setattr(Review, "interactive", decline)
    before = e.row()
    code, out, _ = go(e, "--json", "--again", "--type", "Bug")
    assert code == 20, out  # declined, never exit 1 internal
    after = e.row()
    assert after.type == "Bug" and "type" in after.overrides  # saved through T24
    assert after.links == before.links and after.generation == 0
    assert after.status == "links_failed" and after.created_key == before.created_key


def test_an_empty_link_flag_needs_no_ticketctl_version(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .create_support import plan_doc as doc

    old = "ticketctl 0.36.9\n"
    e = failed_draft(
        tmp_path, pty_tty, monkeypatch, ticketctl_version=old, plan=doc(key=f"{KEY0}:1")
    )
    answer_ok(e)
    code, out, _ = go(e, "--json", "--again", "--link", "")
    assert code == 0, out
    assert e.row().links == () and [a for a in e.calls() if a == ["--version"]] == []


def test_a_drop_only_link_edit_needs_no_ticketctl_version(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, ticketctl_version="ticketctl 0.36.9\n")
    code, out, _ = go(e, "--json", "--link", "")  # a link-only run that only removes writes
    assert code == 0, out
    assert [x.step for x in e.row().links] == ["done"] and link_calls(e) == []
    assert [a for a in e.calls() if a == ["--version"]] == []


def test_a_link_only_run_on_an_old_ticketctl_exits_12_tool_too_old(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, ticketctl_version="ticketctl 0.36.9\n")
    yes(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 12
    err = error_of(out)
    assert err["code"] == "tool_too_old" and err["details"]["minimum"] == "0.37.0"
    assert link_calls(e) == [] and steps(e) == ["done", "failed"]


# --- R5: link_ran only after the edit and the records are saved -------------------------------


def test_link_ran_is_false_when_the_link_only_edit_cannot_be_saved(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, out=out)
    script_get(e, "PROJ-9")
    unchanged(e, "PROJ-9")
    unchanged(e, "PROJ-2")
    yes(monkeypatch)

    def refuse(s: Any, new: Any) -> None:
        raise CliError("unavailable", "the draft could not be updated", reason="locked")

    monkeypatch.setattr(links, "_save_edit", refuse)
    code, _, _ = go(
        e, "--json", "--link", "Relates:inward:PROJ-2", "--link", "Clones:inward:PROJ-9"
    )
    assert code == 12
    assert hook_payloads(out) == []  # post-create does not run: no link step ran


def test_link_ran_is_true_when_an_unchanged_link_only_run_is_saved(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, out=out)
    unchanged(e, "PROJ-2")
    code, _, _ = go(e, "--json")
    assert code == 0
    [payload] = hook_payloads(out)
    assert payload["result"] == "created" and payload["link_step"] == "done"


# --- R6: no accept without a key --------------------------------------------------------------


def test_already_created_without_a_key_offers_no_accept_with_links() -> None:
    from types import SimpleNamespace

    from ticket_create.create import Review

    def offered(existing_key: str | None) -> tuple[str, ...]:
        screen = SimpleNamespace(
            state="already_created",
            existing_key=existing_key,
            links=2,
            offered=lambda cut: ("e",),
        )
        review: Any = object.__new__(Review)
        planned: Any = SimpleNamespace(screen=screen)
        return review._offered(planned, 1, True, False)

    assert "accept" not in offered(None)  # a keyless match has nothing to accept
    assert offered("PROJ-7") == ("accept", "v", "e")


# --- R7: no re-plan after an override ---------------------------------------------------------


def test_a_stale_ticket_after_a_link_override_is_not_written_again(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, held=(BLOCKS,))
    answer_ok(e)
    script_plan(e, "PROJ-1", times=None)
    escalating_write(e, "PROJ-1", then_ok=False)
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", "--other=PROJ-1", "--override-escalation"],
        stdout_json=envelope("stale_ticket", reason="stale_ticket"),
        schema=ERR_SCHEMA,
        exit=20,
    )
    asked: list[str] = []
    monkeypatch.setattr(
        "ticket_create.sprint.ask", lambda s, items, facts, prompt: asked.append(prompt) or True
    )
    code, out, _ = go(e, "--json")
    assert code == 12 and error_of(out)["code"] == "partial"
    assert len(asked) == 1 and len(link_writes(e)) == 2  # no override against an unseen plan
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 1  # and no re-plan
    assert steps(e) == ["failed"]


# --- R8: a failed write after the yes of a link-only run is a partial -------------------------


@pytest.mark.parametrize(
    ("exit_code", "code", "extra"),
    [
        (11, "vetoed", {}),
        (12, "rejected", {}),
        (13, "escalated", {"details": {"escalated_hooks": ["pre-link"]}}),
        (22, "invalid_request", {"reason": "invalid_value"}),
    ],
)
def test_a_failed_link_write_in_a_link_only_run_is_a_partial_with_the_key_and_step(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    code: str,
    extra: dict[str, Any],
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", "--other=PROJ-2"],
        stdout_json=envelope(code, **extra),
        schema=ERR_SCHEMA,
        exit=exit_code,
    )
    answers(monkeypatch, "y", "n")  # the screen, then (for 13) the override question
    got, out, _ = go(e, "--json")
    assert got == 12, out
    err = error_of(out)
    assert err["code"] == "partial"
    assert err["details"]["key"] == KEY and err["details"]["step"] == "link_add"
    assert "hook" not in err["details"]
    assert "links done: 1; not done: 2" in err["message"]
    assert steps(e) == ["done", "failed"]


def test_a_stale_ticket_in_a_link_only_run_is_a_partial_without_a_new_plan(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward", times=None)
    script_write_fail(e, "PROJ-2", 20, "stale_ticket", reason="stale_ticket")
    yes(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 12
    err = error_of(out)
    assert err["code"] == "partial"
    assert err["details"]["key"] == KEY and err["details"]["step"] == "link_add"
    assert len(link_writes(e)) == 1
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 1  # no re-plan after the screen
    assert steps(e)[1] == "failed"


def test_a_signal_remembered_before_the_next_link_is_a_partial_with_the_key(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = both_failed(tmp_path, pty_tty, monkeypatch)
    yes(monkeypatch)
    signal_in_first_write(monkeypatch, signal.SIGTERM)
    code, out, _ = go(e, "--json")
    assert code == 12
    err = error_of(out)
    assert err["code"] == "partial"
    assert err["details"] == {"key": KEY, "step": "link_add"}


# --- R9: the re-reads of one step share one budget --------------------------------------------


def test_one_slow_other_ticket_read_does_not_spend_the_budget_of_the_rest(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_ok(env)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(env, other, kind=kind, direction=direction)
        script_write_ok(env, other)
    now = [0.0]

    def clock() -> float:
        now[0] += 25.0  # every look at the clock spends 25 s of the 60
        return now[0]

    monkeypatch.setattr(links, "_clock", clock)
    code, out, _ = go(env, "--json")
    assert code == 12
    err = error_of(out)
    assert err["code"] == "partial" and err["details"]["step"] == "link_dry_run"
    assert len(link_writes(env)) == 1  # link 1 fit in the budget, link 2 found it spent
    assert steps(env) == ["done", "failed"]


# --- R11: the counts of a link run that ends before the yes ------------------------------------


def test_post_create_counts_the_pending_links_of_a_declined_chained_link_run(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    from ticket_create import drafts

    from .test_create_sprint import add_ok, add_plan, open_sprint

    pending = stored((BLOCKS, "pending"), (RELATES, "pending"))
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=pending,
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", step="failed"),
        out=out,
    )
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
    answers(monkeypatch, "y", "n")  # the sprint is added, the link run is declined
    code, _, _ = go(e, "--json")
    assert code == 20
    [payload] = hook_payloads(out)
    assert payload["sprint_step"] == "done"
    assert payload["link_counts"] == {"total": 2, "done": 0}
    assert payload["link_step"] == "failed"  # pending links are not done
    assert link_writes(e) == []


# --- R14: every failure path of a link write ends it for the signals --------------------------


def spy_end_write(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """``write_may_have_landed`` right after each ``end_write`` (also when it raises)."""
    seen: list[bool] = []
    real = CreateCall.end_write

    def spy(self: CreateCall, record: Any) -> None:
        try:
            real(self, record)
        finally:
            seen.append(self.write_may_have_landed)

    monkeypatch.setattr(CreateCall, "end_write", spy)
    return seen


@pytest.mark.parametrize(("signum", "expected"), SIGNALS)
def test_a_stale_lease_ends_the_write_and_the_deferred_signal_arrives(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
    expected: int,
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_ok(e, "PROJ-2")
    yes(monkeypatch)
    seen = spy_end_write(monkeypatch)
    arm_stale_lease(monkeypatch, then=lambda: signal.raise_signal(signum))
    code, _, _ = go(e, "--json")
    assert code == expected  # nothing was sent: the remembered signal decides
    assert seen == [False] and link_writes(e) == []
    assert lease_count(e) == 0


@pytest.mark.parametrize(("signum", "expected"), SIGNALS)
def test_a_refused_request_ends_the_write_and_the_deferred_signal_arrives(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
    expected: int,
) -> None:
    from ticket_create import ticketctl_client as tc

    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    yes(monkeypatch)

    def write(self: tc.Client, *a: Any, **kw: Any) -> tc.LinkWrite:
        signal.raise_signal(signum)  # remembered, not raised
        raise CliError("internal", "the request failed its grammar")

    monkeypatch.setattr(tc.Client, "link_add_write", write)
    seen = spy_end_write(monkeypatch)
    code, _, _ = go(e, "--json")
    assert code == expected  # nothing was sent and nothing landed before: the signal decides
    assert seen == [False]
    assert lease_count(e) == 0


@pytest.mark.parametrize(("signum", "expected"), SIGNALS)
def test_a_definite_failure_ends_the_write_and_the_deferred_signal_arrives(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
    expected: int,
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_fail(e, "PROJ-2", 12, "rejected")
    yes(monkeypatch)
    signal_in_first_write(monkeypatch, signum)
    seen = spy_end_write(monkeypatch)
    code, _, _ = go(e, "--json")
    assert code == expected  # a definite failure wrote nothing: the signal exit wins
    assert seen == [False] and len(link_writes(e)) == 1
    assert lease_count(e) == 0


@pytest.mark.parametrize(("signum", "expected"), SIGNALS)
def test_a_signal_in_a_link_only_write_is_a_partial_with_one_write(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
    expected: int,
) -> None:
    e = both_failed(tmp_path, pty_tty, monkeypatch)
    yes(monkeypatch)
    signal_in_first_write(monkeypatch, signum)
    code, out, _ = go(e, "--json")
    assert code == 12, out  # never 130, 129 or 143: a write was sent
    assert error_of(out)["code"] == "partial"
    assert len(link_writes(e)) == 1 and steps(e)[0] == "done"
    assert lease_count(e) == 0


def both_failed(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=stored((BLOCKS, "failed"), (RELATES, "failed")),
        status="links_failed",
        created_key=KEY,
        created_url=URL,
    )
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
        script_write_ok(e, other)
    return e


def signal_in_first_write(monkeypatch: pytest.MonkeyPatch, signum: int) -> None:
    from .test_create_links import signal_in_first_link_write

    signal_in_first_link_write(monkeypatch, signum)


def test_a_signal_at_the_link_only_override_question_is_a_partial(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    escalating_write(e, "PROJ-2", then_ok=False)
    asked: list[str] = []

    def read(tty: Any, question: str) -> str | None:
        asked.append(question)
        if len(asked) == 1:
            return "y"
        raise SignalExit(130, signal.SIGINT)

    monkeypatch.setattr("ticket_create.sprint.read_answer", read)
    code, _, _ = go(e, "--json")
    assert code == 130 and len(asked) == 2  # the question was never answered
    assert len(link_writes(e)) == 1
    assert steps(e) == ["done", "failed"] and lease_count(e) == 0
    closed = [r for r in audit_records(e) if r["action"] == "link_add" and r["phase"] == "outcome"]
    assert len(closed) == 1


def test_the_pty_signal_at_the_link_only_override_question(pty: Any, tmp_path: Path) -> None:
    from .test_create_write import start

    e = pty_failed(tmp_path)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    escalating_write(e, "PROJ-2", then_ok=False)
    s = start(pty, e)
    s.wait_for("Add 1 link(s) to")
    s.line("y")
    s.wait_for("Override and create? [y/N]")
    s.send_signal(signal.SIGTERM)  # never answered: the wait must end by itself (bounded)
    assert s.wait_exit(15.0) == 143  # the escalated write landed nothing: the signal decides
    assert len(link_writes(e)) == 1
    assert steps(e) == ["done", "failed"] and lease_count(e) == 0


def pty_failed(tmp_path: Path, *, title: str = "The other ticket", **kw: Any) -> Env:
    from .test_create_links import install_fakes, version

    e = Env(tmp_path)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(
        status="links_failed",
        links=stored((BLOCKS, "done"), (RELATES, "failed")),
        created_key=KEY,
        created_url=URL,
        **kw,
    )
    e.plan(times=None)
    version(e)
    for link in (BLOCKS, RELATES):
        script_get(e, link.other, title=title)
    return e


# --- R15: the stale re-plan of a full create --------------------------------------------------


def one_link_env(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> Env:
    return make_env(tmp_path, pty_tty, monkeypatch, held=(BLOCKS,), **kw)


def link_pairs(e: Env) -> list[tuple[str, str]]:
    return [
        (r["phase"], r["result"]["outcome"]) for r in audit_records(e) if r["action"] == "link_add"
    ]


def test_a_stale_ticket_is_planned_again_once(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = one_link_env(tmp_path, pty_tty, monkeypatch)
    answer_ok(e)
    script_plan(e, "PROJ-1", sha="4" * 64)
    script_plan(e, "PROJ-1", sha="3" * 64)
    script_write_fail(e, "PROJ-1", 20, "stale_ticket", reason="stale_ticket")
    script_write_ok(e, "PROJ-1")
    code, out, _ = go(e, "--json")
    assert code == 0, out
    first, second = link_writes(e)
    assert f"--expect-plan={'4' * 64}" in first and f"--expect-plan={'3' * 64}" in second
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 2
    assert link_pairs(e) == [
        ("attempted", "attempted"),
        ("attempted", "attempted"),
        ("outcome", "failed"),
        ("outcome", "done"),
    ]
    assert steps(e) == ["done"]


def test_a_second_stale_ticket_is_a_partial(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = one_link_env(tmp_path, pty_tty, monkeypatch)
    answer_ok(e)
    script_plan(e, "PROJ-1", sha="4" * 64)
    script_plan(e, "PROJ-1", sha="3" * 64)
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", "--other=PROJ-1"],
        stdout_json=envelope("stale_ticket", reason="stale_ticket"),
        schema=ERR_SCHEMA,
        exit=20,
        times=None,
    )
    code, out, _ = go(e, "--json")
    assert code == 12 and error_of(out)["code"] == "partial"
    assert len(link_writes(e)) == 2
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 2
    assert steps(e) == ["failed"]


def test_a_stale_replan_that_finds_the_link_present_is_done(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = one_link_env(tmp_path, pty_tty, monkeypatch)
    answer_ok(e)
    script_plan(e, "PROJ-1")
    unchanged(e, "PROJ-1")
    script_write_fail(e, "PROJ-1", 20, "stale_ticket", reason="stale_ticket")
    code, out, _ = go(e, "--json")
    assert code == 0, out
    assert len(link_writes(e)) == 1 and steps(e) == ["done"]


def test_a_second_escalation_in_one_link_asks_only_once(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = one_link_env(tmp_path, pty_tty, monkeypatch)
    answer_ok(e)
    script_plan(e, "PROJ-1")
    escalating_write(e, "PROJ-1", then_ok=False)
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", "--other=PROJ-1", "--override-escalation"],
        stdout_json=envelope("escalated", details={"escalated_hooks": ["pre-link"]}),
        schema=ERR_SCHEMA,
        exit=13,
    )
    asked: list[str] = []
    monkeypatch.setattr(
        "ticket_create.sprint.ask", lambda s, items, facts, prompt: asked.append(prompt) or True
    )
    code, out, _ = go(e, "--json")
    assert code == 12 and error_of(out)["code"] == "partial"
    assert len(asked) == 1 and len(link_writes(e)) == 2
    assert steps(e) == ["failed"]


# --- R17: the dry-run of a sprint-only run that goes on to the links ---------------------------


def test_a_link_only_dry_run_of_a_sprint_failed_draft_goes_on_to_the_links(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import drafts

    from .test_create_sprint import add_plan, open_sprint

    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=stored((BLOCKS, "pending"), (RELATES, "pending")),
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    open_sprint(e)
    add_plan(e, times=None)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
    before = e.row()
    code, out, _ = go(e, "--dry-run")
    assert code == 0, out
    assert "state: sprint_only" in out and "state: links_only" in out
    assert [
        a for a in e.calls() if "--yes" in a
    ] == []  # no `sprint add --yes`, no `link add --yes`
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 2
    assert e.row() == before and lease_count(e) == 0


# --- R20: the other tickets are read again after the yes; accept; the veto --------------------


def test_a_link_only_other_ticket_that_changed_after_the_yes_is_not_saved_or_written(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_create_links import GET_SCHEMA, get_doc

    e = failed_draft(tmp_path, pty_tty, monkeypatch, gets=False)
    # the screen reads one title; the re-read right after the yes finds another
    e.scenario.add(
        "ticketctl",
        match=["get", "PROJ-9"],
        stdout_json=get_doc("PROJ-9", title="Old"),
        schema=GET_SCHEMA,
    )
    e.scenario.add(
        "ticketctl",
        match=["get", "PROJ-9"],
        stdout_json=get_doc("PROJ-9", title="New"),
        schema=GET_SCHEMA,
        times=None,
    )
    script_plan(e, "PROJ-9", kind="Clones", direction="inward")
    yes(monkeypatch)
    before = e.row()
    code, out, _ = go(e, "--json", "--link", "Clones:inward:PROJ-9")
    assert code == 12 and error_of(out)["code"] == "lower_failed"
    assert e.row().links == before.links and "links" not in e.row().overrides  # no T23 save
    assert link_writes(e) == []
    assert [r for r in audit_records(e) if r["action"] == "link_add"] == []


def accept_links_env(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, **kw: Any
) -> Env:
    from ticket_create.create import AcceptChosen, Review

    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=(BLOCKS,),
        plan=plan_doc(steps=False, match="PROJ-7", description="Stored body"),
        **kw,
    )
    script_get(e, "PROJ-7")

    def interactive(self: Review, tty: Tty) -> AcceptChosen:
        planned = self.plan()
        self.save_overrides()
        return AcceptChosen(planned, self.actor, self.again)

    monkeypatch.setattr(Review, "interactive", interactive)
    return e


def test_accept_then_a_failed_sprint_writes_no_link(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import drafts

    from .test_create_sprint import add_fail, add_plan, open_sprint

    e = accept_links_env(tmp_path, pty_tty, monkeypatch, sprint=drafts.Sprint(selector="open"))
    open_sprint(e)
    add_plan(e)
    add_fail(e, 11, "vetoed")
    script_plan(e, "PROJ-1")
    script_write_ok(e, "PROJ-1")
    answers(monkeypatch, "y")
    code, out, _ = go(e, "--json")
    assert code == 12 and error_of(out)["code"] == "partial"
    assert link_calls(e) == []  # the sprint step failed first: no link starts
    assert e.row().status == "sprint_failed" and steps(e) == ["pending"]


@pytest.mark.parametrize(("signum", "expected"), SIGNALS)
def test_accept_then_a_failed_link_and_a_signal_is_still_a_partial(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, signum: int, expected: int
) -> None:
    e = accept_links_env(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-1")
    script_write_fail(e, "PROJ-1", 11, "vetoed")
    signal_in_first_write(monkeypatch, signum)
    code, out, _ = go(e, "--json")
    assert code == 12, out  # partial with the key: never 130, 129 or 143
    err = error_of(out)
    assert err["code"] == "partial" and err["details"]["key"] == "PROJ-7"
    assert e.row().created_key == "PROJ-7" and e.row().status == "links_failed"
    assert lease_count(e) == 0


def test_a_pre_create_veto_with_links_writes_nothing(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=(BLOCKS,),
        extra_config={"hooks": {"pre-create": [{"cmd": "exit 1"}]}},
    )
    answer_ok(e)
    script_plan(e, "PROJ-1")
    script_write_ok(e, "PROJ-1")
    code, out, _ = go(e, "--json")
    assert code == 11 and error_of(out)["code"] == "vetoed"
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []
    assert link_calls(e) == []
    assert e.row().status == "ready" and audit_records(e) == []


# --- R21: the transitions table, and what the post-create hook is told --------------------------


def test_the_attempts_and_generation_of_t20_to_t26_follow_the_rows_they_extend() -> None:
    from ticket_create.transitions import TABLE

    from .test_transitions import DOC, INTERFACE

    bases = {
        "T20": "T11",
        "T21": "T15",
        "T22": "T16",
        "T23": "T17",
        "T24": "T9",
        "T25": "T10",
        "T26": "T8",
    }
    for tid, base in bases.items():
        row = next(ln for ln in INTERFACE.splitlines() if ln.startswith(f"| {tid} |"))
        if tid in ("T22", "T23"):  # the paragraph under the table names their rows
            assert "T22 and T23 are the link counterparts of T16 and T17" in INTERFACE
        else:
            assert base in row, f"{tid} no longer names {base}"
        spec, doc = TABLE[tid], DOC[base]
        assert spec.attempts == doc.attempts, tid
        assert spec.generation == doc.generation, tid
        assert spec.outcomes == doc.outcomes, tid
        assert spec.resolves_others == doc.resolves_others, tid


def test_the_post_create_payload_of_a_full_create_names_the_link_step_and_counts(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, out=out)
    answer_ok(e)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
    script_write_ok(e, "PROJ-1")
    script_write_fail(e, "PROJ-2", 12, "rejected")
    code, _, _ = go(e, "--json")
    assert code == 12
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["link_step"] == "failed"
    assert payload["link_counts"] == {"total": 2, "done": 1}


def test_the_post_create_payload_of_a_link_only_run_after_a_failed_write(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, out=out)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_fail(e, "PROJ-2", 11, "vetoed")
    yes(monkeypatch)
    code, _, _ = go(e, "--json")
    assert code == 12
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["link_step"] == "failed"
    assert payload["link_counts"] == {"total": 2, "done": 1} and payload["key"] == KEY


def test_a_link_only_run_that_ends_before_the_yes_runs_no_post_create(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch, out=out)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    yes(monkeypatch, "n")
    code, _, _ = go(e, "--json")
    assert code == 20 and hook_payloads(out) == []


def test_the_combined_hash_is_the_sha256_of_each_plan_hash_and_a_newline() -> None:
    import hashlib
    from types import SimpleNamespace

    def plan(sha: str) -> Any:
        return SimpleNamespace(plan=SimpleNamespace(plan_sha256=sha))

    got = links.combined_hash([plan("a" * 64), plan("b" * 64)])
    assert got == hashlib.sha256(f"{'a' * 64}\n{'b' * 64}\n".encode("ascii")).hexdigest()
    assert got != links.combined_hash([plan("b" * 64), plan("a" * 64)])  # link order counts


def test_the_record_is_marked_sent_before_the_call_and_the_lease_renews_around_it(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from ticket_create import ticketctl_client as tc

    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_ok(e, "PROJ-2")
    yes(monkeypatch)
    events: list[str] = []
    depth = [0]
    real_mark = CreateCall.mark_sent
    real_write = tc.Client.link_add_write
    real_renewing = Lease.renewing

    def mark(self: CreateCall, record: Any) -> None:
        events.append("mark_sent")
        real_mark(self, record)

    def write(self: tc.Client, *a: Any, **kw: Any) -> tc.LinkWrite:
        events.append(f"send depth={depth[0]}")
        return real_write(self, *a, **kw)

    @contextmanager
    def renewing(self: Lease) -> Any:
        depth[0] += 1
        try:
            with real_renewing(self):
                yield
        finally:
            depth[0] -= 1

    monkeypatch.setattr(CreateCall, "mark_sent", mark)
    monkeypatch.setattr(tc.Client, "link_add_write", write)
    monkeypatch.setattr(Lease, "renewing", renewing)
    code, out, _ = go(e, "--json")
    assert code == 0, out
    assert events == ["mark_sent", "send depth=1"]  # marked first, sent inside the renewal


# --- R12, R13 --------------------------------------------------------------------------------


def test_the_screen_never_drops_a_fact_even_without_asserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_create import review

    from .test_review_screen import values

    monkeypatch.setattr(review, "MAX_FACTS", 3)
    with pytest.raises(ValueError, match="never dropped"):
        review.build_facts(values(), 80)


# --- R18, R19: the link-only screen on a terminal -----------------------------------------------

SHA3 = "3" * 64


def screen_env(tmp_path: Path, *, title: str = "The other ticket") -> Env:
    e = pty_failed(tmp_path, title=title)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward", sha=SHA3)
    script_write_ok(e, "PROJ-2")
    return e


def test_the_link_only_screen_shows_the_combined_hash_the_facts_and_a_clean_title(
    pty: Any, tmp_path: Path
) -> None:
    import hashlib

    from .test_create_write import start

    e = screen_env(tmp_path, title="A <b>hostile</b> title \x1b[31m")
    s = start(pty, e)
    s.wait_for(f"Add 1 link(s) to {KEY}? [y/N]")
    screen = s.screen
    rows = screen.splitlines()
    combined = hashlib.sha256(f"{SHA3}\n".encode("ascii")).hexdigest()
    assert f"plan: {combined}" in rows and f"ticket: {KEY}" in rows
    assert "site: main" in rows and "links: 1" in rows
    assert "Story: A <b>hostile</b> title" in screen and "\x1b[31m" not in screen
    s.line("n")
    assert s.wait_exit() == 20
    assert link_writes(e) == []


def test_a_forged_other_ticket_title_cannot_add_fact_rows_at_24_rows(
    pty: Any, tmp_path: Path
) -> None:
    from .test_create_write import start

    forged = "odd\nticket: FAKE-1\nplan: " + "f" * 64
    e = screen_env(tmp_path, title=forged)
    s = start(pty, e, rows=24)
    s.wait_for(f"Add 1 link(s) to {KEY}? [y/N]")
    lines = [ln for ln in s.screen.splitlines() if ln.strip()]
    assert [ln for ln in lines if ln.startswith("ticket:")] == [f"ticket: {KEY}"]
    assert len([ln for ln in lines if ln.startswith("plan:")]) == 1
    # The newlines of the title stay inside the gutter zone: every forged line carries the gutter
    # and sits above the facts block (the sprint screen's rule, here for the other ticket's text).
    forged_rows = [i for i, ln in enumerate(lines) if "FAKE-1" in ln or "ffffffff" in ln]
    assert forged_rows and all(lines[i].startswith("│ ") for i in forged_rows)
    first_fact = next(i for i, ln in enumerate(lines) if ln.startswith("site:"))
    assert max(forged_rows) < first_fact
    facts = lines[first_fact:-1]  # the prompt is the last row
    assert [ln.split(":")[0] for ln in facts] == ["site", "project", "ticket", "links", "plan"]
    s.line("n")
    assert s.wait_exit() == 20


def test_a_cut_item_refuses_y_on_the_link_only_screen(pty: Any, tmp_path: Path) -> None:
    from .test_create_write import start

    long_title = "\n".join(f"line {i} of a very long title of the other ticket" for i in range(40))
    e = screen_env(tmp_path, title=long_title)
    s = start(pty, e, rows=10)
    s.wait_for(f"Add 1 link(s) to {KEY}? [y/N]")
    s.line("y")  # the screen cut an item: y is refused
    assert s.wait_exit() == 20
    assert link_writes(e) == [] and steps(e) == ["done", "failed"]


def test_a_resize_drops_the_answer_of_the_link_only_screen(pty: Any, tmp_path: Path) -> None:
    import time

    from .test_create_write import start

    e = screen_env(tmp_path)
    s = start(pty, e)
    s.wait_for(f"Add 1 link(s) to {KEY}? [y/N]")
    s.resize(24, 100)
    s.line("y")  # typed for the old size
    time.sleep(0.5)
    assert link_writes(e) == []
    s.wait_for(f"Add 1 link(s) to {KEY}? [y/N]")
    s.line("y")
    assert s.wait_exit() == 0
    assert len(link_writes(e)) == 1 and steps(e) == ["done", "done"]


def test_v_shows_every_cut_item_and_y_then_writes_the_links_of_a_full_create(
    pty: Any, tmp_path: Path
) -> None:
    from .test_create_links import pty_env
    from .test_create_review import CUT_PROMPT, page_through
    from .test_create_write import start

    long_title = "\n".join(f"line {i} of a very long title of the other ticket" for i in range(40))
    e = pty_env(tmp_path, held=(BLOCKS,), title=long_title)
    answer_ok(e)
    script_plan(e, "PROJ-1")
    script_write_ok(e, "PROJ-1")
    s = start(pty, e, rows=19)
    s.wait_for(CUT_PROMPT)
    s.line("v")
    s.wait_for("cut item 1 of")
    page_through(s)  # every cut item was shown: the normal prompt
    s.line("y")
    assert s.wait_exit() == 0
    assert len(link_writes(e)) == 1 and steps(e) == ["done"]
