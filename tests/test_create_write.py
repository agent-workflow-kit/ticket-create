"""``create``'s write step (issue #37; Create order, step 6, Lower tool exits, T10 to T14).

The in-process tests stand in for the human's ``y`` (``Review.interactive`` returns ``Approved``)
and run everything else for real: the gate, the plan round and the write against the fake
``ticketctl``, the lease, the work directory, the audit and log files and ``cli.main``'s output.
The escalation question and the kill test need a terminal and run the real command in a child on
a pseudo-terminal.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from ticket_create import audit, create, drafts, lease, transitions
from ticket_create import ticketctl_client as tc
from ticket_create.create import Approved, Review
from ticket_create.errors import CliError
from ticket_create.state import open_store
from ticket_create.terminal import Tty

from .create_support import D0, HASH1, KEY0, Env, plan_doc
from .pty_session import PtySession
from .support import load_sample
from .test_create_finish import (
    assert_clean,
    audit_records,
    guarded_signals,  # noqa: F401 - autouse
    lease_count,
    log_events,
    pairs,
)
from .test_ticketctl_client import envelope

OK = load_sample("ticketctl", "create-ok")
REUSED = load_sample("ticketctl", "create-reused")
CREATE_SCHEMA = "ticketctl/cli/create.json"
ERR_SCHEMA = "ticketctl/cli/error.json"
KEY = OK["key"]
URL = OK["url"]
Pty = Callable[..., PtySession]


@pytest.fixture
def pty_tty() -> Iterator[Tty]:
    master, slave = os.openpty()
    tty = Tty(slave)
    try:
        yield tty
    finally:
        tty.close()  # the command closes it too; close is idempotent
        os.close(master)


def approve(monkeypatch: pytest.MonkeyPatch) -> None:
    """The human says yes to the first plan (``--again`` as the call gave it)."""

    def interactive(self: Review, tty: Tty) -> Approved:
        planned = self.plan()
        self.save_overrides()
        assert planned.plan is not None
        return Approved(planned, planned.plan.plan_sha256, self.actor, self.again)

    monkeypatch.setattr(Review, "interactive", interactive)


@pytest.fixture
def env(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:  # noqa: F811
    e = Env(tmp_path)
    e.seed()
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    return e


def answer_ok(env: Env, doc: dict[str, Any] | None = None, *, times: int | None = 1) -> None:
    env.scenario.add(
        "ticketctl",
        match=["create", "--yes"],
        stdout_json=OK if doc is None else doc,
        schema=CREATE_SCHEMA,
        times=times,
    )


def answer_fail(
    env: Env,
    exit: int,
    code: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    message: str = "provider text",
    outcome_unknown: bool = False,
    times: int | None = 1,
    doc: dict[str, Any] | None = None,
) -> None:
    """Script a failing write; a ``doc`` or an exit the schema does not know is given as is."""
    body = doc or envelope(
        code, reason=reason, details=details, message=message, outcome_unknown=outcome_unknown
    )
    checked = doc is None and exit in (2, 10, 11, 12, 13, 20, 21, 22)
    env.scenario.add(
        "ticketctl",
        match=["create", "--yes"],
        stdout=None if checked else json.dumps(body),
        stdout_json=body if checked else None,
        schema=ERR_SCHEMA if checked else None,
        exit=exit,
        times=times,
    )


def writes(env: Env) -> list[list[str]]:
    return [a for a in env.calls() if a[:2] == ["create", "--yes"]]


def go(env: Env, *args: str) -> tuple[int, str, str]:
    return env.run(*args, human=True)


def attempts(env: Env) -> list[tuple[str, int]]:
    return [(a.outcome, a.generation) for a in env.row().attempts]


# --- exit 0 --------------------------------------------------------------------------------


def test_created_records_the_ticket_the_attempt_and_the_audit_pair(env: Env) -> None:
    answer_ok(env)
    code, out, _ = go(env)
    assert code == 0
    assert KEY in out and URL in out
    row = env.row()
    assert (row.status, row.created_key, row.created_url) == ("created", KEY, URL)
    [att] = row.attempts
    assert (att.n, att.outcome, att.ticket_key, att.generation) == (1, "created", KEY, 0)
    assert att.key == KEY0 and att.plan_sha256 == HASH1
    assert att.ticketctl_attempt_id == OK["attempt_id"]
    assert pairs(env) == [("attempted", "create", "attempted"), ("outcome", "create", "created")]
    [attempted, outcome] = audit_records(env)
    assert attempted["attempt_id"] == outcome["attempt_id"] == att.attempt_id
    assert attempted["target"] == "main/PROJ"
    assert attempted["inputs"]["dedupe_key"] == KEY0
    assert attempted["inputs"]["plan_sha256"] == HASH1
    assert attempted["inputs"]["override_escalation"] is None
    assert outcome["result"]["key"] == KEY and outcome["result"]["reused"] is False
    assert outcome["result"]["ticketctl_attempt_id"] == OK["attempt_id"]
    assert_clean(env)


def test_the_write_call_repeats_the_plan_call_with_yes_and_the_plan_hash(env: Env) -> None:
    answer_ok(env)
    assert go(env)[0] == 0
    [plan_argv] = env.plan_calls()[:1]
    [argv] = writes(env)
    assert argv[:3] == ["create", "--yes", "--json"]
    assert f"--expect-plan={HASH1}" in argv
    assert f"--dedupe-key={KEY0}" in argv and "--actor=human:tester" in argv
    assert "--dry-run" not in argv and "--override-escalation=ticketctl" not in argv
    assert not [a for a in argv if a.startswith("--decision-id")]
    # the same files and flags as the plan, apart from the mode and the hash
    same = [a for a in plan_argv if a not in ("--dry-run",)]
    assert [a for a in argv if a not in ("--yes",) and not a.startswith("--expect-plan")] == same
    # text never travels in argv
    assert not [a for a in argv if "Stored title" in a or "Stored body" in a]


def test_reused_is_recorded_as_reused_and_the_status_is_created(env: Env) -> None:
    answer_ok(env, REUSED)
    code, out, _ = go(env, "--json")
    assert code == 0
    assert json.loads(out)["ticket"]["reused"] is True
    assert attempts(env) == [("reused", 0)] and env.row().status == "created"
    assert pairs(env)[-1] == ("outcome", "create", "reused")
    assert audit_records(env)[-1]["result"]["reused"] is True


def test_created_json_and_golden(env: Env) -> None:
    answer_ok(env)
    code, out, _ = go(env, "--json")
    assert code == 0 and out.isascii()
    doc = json.loads(out)
    doc["draft"]["attempts"] = [
        {**a, "attempt_id": "A" * 22, "started_at": "2026-01-02T03:04:05.123456Z"}
        for a in doc["draft"]["attempts"]
    ]
    doc["attempt"] = {
        **doc["attempt"],
        "attempt_id": "A" * 22,
        "started_at": doc["draft"]["attempts"][0]["started_at"],
    }
    assert doc["ticket"] == {"key": KEY, "url": URL, "reused": False}
    assert doc["dry_run"] is False and doc["sprint_step"] == "none"
    golden.assert_golden("cli", "create", "write-created", doc)


def test_outcome_unknown_json_golden(env: Env) -> None:
    answer_fail(env, 12, "timeout", outcome_unknown=True)
    code, out, _ = go(env, "--json")
    assert code == 12 and out.isascii()
    doc = json.loads(out)
    stamp = "2026-01-02T03:04:05.123456Z"
    for a in [*doc["draft"]["attempts"], doc["attempt"], doc["error"]["details"]["attempt"]]:
        a.update(attempt_id="A" * 22, started_at=stamp)
    assert doc["error"]["code"] == "outcome_unknown" and doc["ticket"] is None
    golden.assert_golden("cli", "create", "write-outcome-unknown", doc)


def test_the_post_create_attempt_facts_are_set(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    answer_ok(env)
    seen: list[Any] = []
    real = create.CreateCall.finish

    def spy(self: create.CreateCall, parts: Any) -> None:
        seen.append((self.last_create_attempt, self.ticket_key))
        real(self, parts)

    monkeypatch.setattr(create.CreateCall, "finish", spy)
    assert go(env)[0] == 0
    [(facts, key)] = seen
    assert facts.outcome == "created" and facts.n == 1 and facts.plan_sha256 == HASH1
    assert facts.dedupe_key == KEY0 and key == KEY


# --- the Lower tool exits table, one test per row --------------------------------------------

ROWS: list[tuple[str, int, str, str | None, bool, str, str, str | None, int]] = [
    # name, exit, code, reason, outcome_unknown flag, attempt outcome, status, error code, exit
    ("vetoed", 11, "vetoed", None, False, "failed", "ready", "vetoed", 11),
    (
        "unknown_flag",
        12,
        "provider_changed",
        None,
        True,
        "unknown",
        "unknown",
        "outcome_unknown",
        12,
    ),
    (
        "unknown_code",
        12,
        "outcome_unknown",
        None,
        False,
        "unknown",
        "unknown",
        "outcome_unknown",
        12,
    ),
    ("partial", 12, "partial", None, False, "unknown", "unknown", "outcome_unknown", 12),
    ("rejected", 12, "rejected", None, False, "failed", "ready", "lower_failed", 12),
    ("auth", 12, "auth_required", None, False, "failed", "ready", "lower_failed", 12),
    ("timeout_definite", 12, "timeout", None, False, "failed", "ready", "lower_failed", 12),
    ("other_12", 12, "lookup_incomplete", None, False, "failed", "ready", "lower_failed", 12),
    ("confirmation", 13, "confirmation_required", None, False, "failed", "ready", "internal", 1),
    ("usage_2", 2, "usage", "invalid_combination", False, "failed", "ready", "internal", 1),
    ("declined_20", 20, "declined", "declined", False, "failed", "ready", "internal", 1),
    ("already_exists", 20, "already_exists", None, False, "failed", "ready", "refused", 20),
    ("ambiguous", 21, "ambiguous_site", None, False, "failed", "ready", "ambiguous", 21),
    ("blocked_22", 22, "invalid_request", "invalid_value", False, "failed", "ready", None, 22),
    ("not_found_10", 10, "not_found", None, False, "failed", "ready", None, 22),
    ("other_exit", 7, "whatever", None, False, "failed", "ready", "lower_failed", 12),
]


@pytest.mark.parametrize(
    ("name", "exit", "code", "reason", "unk", "outcome", "status", "err", "want"),
    ROWS,
    ids=[r[0] for r in ROWS],
)
def test_every_row_of_the_lower_tool_exits_table(
    env: Env,
    name: str,
    exit: int,
    code: str,
    reason: str | None,
    unk: bool,
    outcome: str,
    status: str,
    err: str | None,
    want: int,
) -> None:
    doc = load_sample("ticketctl", "error-already-exists") if code == "already_exists" else None
    answer_fail(env, exit, code, reason=reason, outcome_unknown=unk, doc=doc)
    got, out, stderr = go(env, "--json")
    assert got == want, (out, stderr)
    assert attempts(env) == [(outcome, 0)] and env.row().status == status
    assert len(writes(env)) == 1  # never retried
    last = audit_records(env)[-1]
    assert (last["phase"], last["result"]["outcome"]) == ("outcome", outcome)
    assert env.row().created_key is None
    if err is not None:
        assert json.loads(out)["error"]["code"] == err
    assert_clean(env)


def test_outcome_unknown_carries_the_attempt_in_its_details(env: Env) -> None:
    answer_fail(env, 12, "timeout", outcome_unknown=True)
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert error["code"] == "outcome_unknown" and error["outcome_unknown"] is True
    [att] = env.row().attempts
    assert error["details"]["attempt"]["attempt_id"] == att.attempt_id
    assert error["details"]["attempt"]["outcome"] == "unknown"
    assert audit_records(env)[-1]["result"]["outcome"] == "unknown"


@pytest.mark.parametrize("exit", [1, 129, 130, 143])
def test_exit_one_and_signal_exits_keep_the_attempt_unknown(env: Env, exit: int) -> None:
    env.scenario.add("ticketctl", match=["create", "--yes"], exit=exit, stdout="not json")
    code, _, _ = go(env)
    assert code == 12  # the write may have landed: never exit 1 or a signal code
    assert attempts(env) == [("unknown", 0)] and env.row().status == "unknown"
    assert audit_records(env)[-1]["result"]["outcome"] == "unknown"
    assert len(writes(env)) == 1
    assert_clean(env)


def test_exit_zero_without_a_usable_key_keeps_the_attempt_unknown(env: Env) -> None:
    answer_ok(env, {**OK, "url": "javascript:alert(1)"})
    code, _, _ = go(env)
    assert code == 12 and attempts(env) == [("unknown", 0)]
    assert env.row().created_key is None and env.row().status == "unknown"


def test_unreadable_output_keeps_the_attempt_unknown(env: Env) -> None:
    env.scenario.add("ticketctl", match=["create", "--yes"], stdout="{")
    assert go(env)[0] == 12
    assert attempts(env) == [("unknown", 0)]


def test_a_missing_ticketctl_is_a_definite_failure(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    err = CliError("tool_missing", "ticketctl was not found", details={"tool": "ticketctl"})
    monkeypatch.setattr(
        tc.Client,
        "create_write",
        lambda self, *a, **k: tc.CreateWrite("failed", "tool_missing", error=err),
    )
    code, _, _ = go(env)
    assert code == 12
    assert attempts(env) == [("failed", 0)] and env.row().status == "ready"
    assert audit_records(env)[-1]["result"]["outcome"] == "failed"


# --- before the call -------------------------------------------------------------------------


def test_a_changed_input_file_exits_1_input_changed_and_sends_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interactive(self: Review, tty: Tty) -> Approved:
        planned = self.plan()
        planned.workdir.body_file.write_text("swapped body")
        return Approved(planned, HASH1, self.actor, False)

    monkeypatch.setattr(Review, "interactive", interactive)
    answer_ok(env)
    code, out, _ = go(env, "--json")
    assert code == 1
    assert json.loads(out)["error"]["reason"] == "input_changed"
    assert writes(env) == [] and audit_records(env) == []
    assert env.row().status == "ready" and env.row().attempts == ()
    assert_clean(env)


def test_a_failed_audit_write_exits_1_with_the_draft_unchanged(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: audit.AuditWriter, entry: audit.AuditEntry) -> dict[str, Any]:
        raise audit.AuditWriteError("audit.jsonl", "disk full")

    monkeypatch.setattr(audit.AuditWriter, "append", refuse)
    answer_ok(env)
    before = env.row()
    code, _, err = go(env)
    assert code == 1 and "audit" in err
    assert env.row() == before and writes(env) == []
    assert_clean(env)


def test_a_lost_lease_before_t10_exits_12_unavailable_and_sends_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stale(self: lease.Lease) -> None:
        raise lease.LeaseLost("stale")

    monkeypatch.setattr(lease.Lease, "check_fresh", stale)
    answer_ok(env)
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert (error["code"], error["reason"]) == ("unavailable", "locked")
    assert writes(env) == [] and env.row().attempts == () and env.row().status == "ready"
    # the attempted record is paired by the finish step: nothing was sent
    assert pairs(env) == [("attempted", "create", "attempted"), ("outcome", "create", "failed")]
    assert audit_records(env)[-1]["result"]["code"] == "not_sent"
    assert_clean(env)


def test_a_stolen_lease_token_makes_t10_refuse_and_nothing_is_sent(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = transitions.apply

    def steal(conn: Any, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T10":
            conn.execute("UPDATE lease SET token = ?", ("f" * 32,))
            conn.commit()
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", steal)
    answer_ok(env)
    code, _, _ = go(env)
    assert code == 12 and writes(env) == []
    assert env.row().attempts == () and env.row().status == "ready"


def test_a_signal_remembered_before_a_refused_t10_is_raised_by_end_write(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = transitions.apply

    def sig_then_refuse(conn: Any, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T10":
            signal.raise_signal(signal.SIGTERM)  # deferred: remembered, not raised
            raise lease.LeaseLost("gone")
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", sig_then_refuse)
    answer_ok(env)
    code, _, _ = go(env)
    assert code == 143 and writes(env) == []  # nothing was written: the signal decides


# --- after the call --------------------------------------------------------------------------


def test_a_lost_lease_after_the_call_reports_the_key_and_keeps_the_audit(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = transitions.apply

    def lose(conn: Any, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T11":
            raise lease.LeaseLost("taken over")
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", lose)
    answer_ok(env)
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert error["code"] == "unavailable" and error["details"]["key"] == KEY
    assert audit_records(env)[-1]["result"]["key"] == KEY
    assert audit_records(env)[-1]["result"]["outcome"] == "created"
    assert attempts(env) == [("unknown", 0)]  # the transaction did not commit


def refuse_transition(monkeypatch: pytest.MonkeyPatch, wanted: set[str], exc: Exception) -> None:
    real = transitions.apply

    def refuse(conn: Any, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid in wanted:
            raise exc
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", refuse)


@pytest.mark.parametrize(
    "exc",
    [lease.LeaseLost("taken over"), sqlite3.OperationalError("database is locked")],
    ids=["lost", "busy"],
)
def test_a_refused_t11_shows_the_key_in_text_mode(
    env: Env, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    refuse_transition(monkeypatch, {"T11"}, exc)
    answer_ok(env)
    code, out, err = go(env)  # no --json: the human reads the text
    assert code == 12
    assert KEY in out + err


def test_a_busy_database_after_the_call_still_reports_the_key(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_transition(monkeypatch, {"T11"}, sqlite3.OperationalError("database is locked"))
    answer_ok(env)
    code, out, err = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert (error["code"], error["reason"]) == ("unavailable", None)  # not a lost lease
    assert error["details"]["key"] == KEY and error["outcome_unknown"] is not True
    assert KEY in error["message"]
    assert audit_records(env)[-1]["result"]["outcome"] == "created"
    assert attempts(env) == [("unknown", 0)]  # the transaction did not commit


@pytest.mark.parametrize("kind", ["rejected", "already_exists"])
@pytest.mark.parametrize(
    "exc",
    [sqlite3.OperationalError("database is locked"), lease.LeaseLost("taken over")],
    ids=["busy", "lost"],
)
def test_a_refused_t12_or_t13_leaves_the_attempt_unknown_with_a_warning(
    env: Env, monkeypatch: pytest.MonkeyPatch, kind: str, exc: Exception
) -> None:
    refuse_transition(monkeypatch, {"T12", "T13"}, exc)
    if kind == "already_exists":
        answer_fail(env, 20, "already_exists", doc=load_sample("ticketctl", "error-already-exists"))
        want = 20
    else:
        answer_fail(env, 12, "rejected")
        want = 12
    code, out, _ = go(env, "--json")
    assert code == want
    assert attempts(env) == [("unknown", 0)] and env.row().status == "unknown"
    assert audit_records(env)[-1]["result"]["outcome"] == "failed"  # what ticketctl said
    warned = [w for w in log_events(env, "warning") if w["code"] == "attempt_not_resolved"]
    assert len(warned) == 1 and warned[0]["draft_id"] == D0
    assert len(writes(env)) == 1
    assert_clean(env)


def signal_during_the_call(monkeypatch: pytest.MonkeyPatch, signum: int) -> None:
    """The signal arrives after the write call was marked sent, while ticketctl runs."""
    real = tc.Client.create_write

    def write(self: tc.Client, *args: Any, **kw: Any) -> tc.CreateWrite:
        signal.raise_signal(signum)  # remembered, not raised: the signals are deferred
        return real(self, *args, **kw)

    monkeypatch.setattr(tc.Client, "create_write", write)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_during_the_call_never_changes_a_landed_write(
    env: Env, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    answer_ok(env)
    signal_during_the_call(monkeypatch, signum)
    code, out, _ = go(env)
    assert code == 0 and KEY in out
    assert env.row().status == "created" and attempts(env) == [("created", 0)]
    assert_clean(env)


def test_a_signal_during_an_unknown_answer_is_still_outcome_unknown(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.scenario.add("ticketctl", match=["create", "--yes"], stdout="{", exit=1)
    signal_during_the_call(monkeypatch, signal.SIGHUP)
    code, _, _ = go(env)
    assert code == 12 and attempts(env) == [("unknown", 0)]


def test_a_signal_during_a_definite_failure_is_raised_once_nothing_was_written(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_fail(env, 12, "rejected")
    signal_during_the_call(monkeypatch, signal.SIGTERM)
    code, _, _ = go(env)
    assert code == 143 and attempts(env) == [("failed", 0)]  # end_write raised the signal
    assert audit_records(env)[-1]["result"]["outcome"] == "failed"
    assert_clean(env)


class RenewalDepth:
    """Counts the ``Lease.renewing`` blocks that are open right now."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.depth = 0
        real = lease.Lease.renewing
        depth = self

        @contextmanager
        def spy(this: lease.Lease) -> Iterator[None]:
            depth.depth += 1
            try:
                with real(this):
                    yield
            finally:
                depth.depth -= 1

        monkeypatch.setattr(lease.Lease, "renewing", spy)


def test_the_write_budget_does_not_outlive_the_lease(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease is renewed while the write call runs (a 300 s call outlasts a 60 s lease).

    The interactive loop is patched away, so the only renewal that can be open when the call
    starts is the write step's own.
    """
    renewal = RenewalDepth(monkeypatch)
    during: list[int] = []
    real = tc.Client.create_write

    def write(self: tc.Client, *args: Any, **kw: Any) -> tc.CreateWrite:
        during.append(renewal.depth)  # the fake ticketctl runs inside this call
        return real(self, *args, **kw)

    monkeypatch.setattr(tc.Client, "create_write", write)
    answer_ok(env)
    assert go(env)[0] == 0
    assert during == [1]
    assert renewal.depth == 0


def test_the_lease_is_renewed_while_the_override_question_is_open(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human who takes over a minute on the second question must not lose the lease."""
    e = escalated_env(tmp_path)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    renewal = RenewalDepth(monkeypatch)
    asked: list[tuple[str, int]] = []

    def answer(tty: Tty, question: str) -> str:
        asked.append((question, renewal.depth))
        return "y"

    monkeypatch.setattr(create, "read_answer", answer)
    assert go(e)[0] == 0
    [(question, depth)] = asked
    assert question.startswith("A hook asked for review") and depth == 1
    assert len(writes(e)) == 2 and renewal.depth == 0


# --- --again ---------------------------------------------------------------------------------


def test_again_raises_the_generation_and_forgets_the_old_ticket(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_ok(e)
    code, _, _ = go(e, "--again")
    assert code == 0
    [argv] = writes(e)
    assert f"--dedupe-key={KEY0}:1" in argv
    row = e.row()
    assert row.generation == 1 and row.created_key == KEY and row.status == "created"
    assert [(a.generation, a.key, a.outcome) for a in row.attempts] == [(1, f"{KEY0}:1", "created")]


def test_again_with_an_unknown_answer_keeps_the_new_generation_unknown(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_fail(e, 12, "timeout", outcome_unknown=True)
    code, _, _ = go(e, "--again")
    assert code == 12
    row = e.row()
    assert (row.generation, row.status, row.created_key) == (1, "unknown", None)
    assert [(a.generation, a.outcome) for a in row.attempts] == [(1, "unknown")]


def test_a_second_create_after_an_unknown_one_uses_the_same_key(env: Env) -> None:
    answer_fail(env, 12, "timeout", outcome_unknown=True)
    assert go(env)[0] == 12
    answer_ok(env, REUSED)
    assert go(env)[0] == 0
    [first, second] = writes(env)
    assert [a for a in first if a.startswith("--dedupe-key")] == [
        a for a in second if a.startswith("--dedupe-key")
    ]
    # T11 resolves the earlier unknown attempt of the generation to reused with the same key
    assert attempts(env) == [("reused", 0), ("reused", 0)]
    assert env.row().status == "created"


# --- provider text is hostile ----------------------------------------------------------------


def state_files(env: Env) -> dict[str, bytes]:
    state = env.state_home / "ticket-create"
    return {name: (state / name).read_bytes() for name in ("audit.jsonl", "log.jsonl")}


def strings_of(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings_of(k)
            yield from strings_of(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_of(v)


def assert_no_control_text(text: str) -> None:
    bad = [c for c in text if (ord(c) < 32 and c not in "\n") or ord(c) == 127 or c in "\u202e"]
    assert not bad, bad


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_provider_text_is_sanitized_everywhere_it_goes(env: Env, flags: tuple[str, ...]) -> None:
    hostile = "ok\x1b]0;pwned!\x07\x1b[31m red \u202e rtl probe!"
    answer_fail(env, 12, "rejected", message=hostile)
    code, out, err = go(env, *flags)
    assert code == 12
    for text in (out, err):
        assert_no_control_text(text)
    shown = "ok<U+001B>]0;pwned!<U+0007><U+001B>[31m red <U+202E> rtl probe!"
    if flags:  # the object carries the provider's message, with the control characters named
        assert json.loads(out)["error"]["details"]["lower_error"]["message"] == shown
    else:  # the plain text names the code only
        assert "ticketctl create failed (rejected)" in err
    assert "pwned!" not in err
    for name, raw in state_files(env).items():
        assert b"\x1b" not in raw and b"\\u001b" not in raw.lower(), name
        # provider text is never stored; the probes hold "!" and a space, which no random id,
        # hash or base64url value can contain
        assert b"pwned!" not in raw and b"rtl probe!" not in raw, name
        for line in raw.decode().splitlines():
            for text in strings_of(json.loads(line)):
                assert_no_control_text(text)


def test_the_provider_text_probes_cannot_match_a_random_id() -> None:
    # A real attempt id once held "rtl" by chance and failed the grep for the old probe (#116).
    stored = b'{"attempt_id":"oVrtlfZidJqDBedupRyPBw","hash":"pwnedAbC-_9"}'
    assert b"rtl" in stored and b"pwned" in stored  # the old probes collide
    assert b"rtl probe!" not in stored and b"pwned!" not in stored  # the new probes do not


def test_a_hostile_key_or_url_is_not_a_created_ticket(env: Env) -> None:
    env.scenario.add(
        "ticketctl",
        match=["create", "--yes"],
        stdout=json.dumps({**OK, "key": "PROJ-1\x1b[2J"}),
    )
    code, out, err = go(env)
    assert code == 12 and "\x1b" not in out + err
    assert attempts(env) == [("unknown", 0)]


def test_the_log_records_the_lower_call_without_text(env: Env) -> None:
    answer_ok(env)
    assert go(env)[0] == 0
    calls = [e for e in log_events(env, "lower_call") if e.get("call") == "create"]
    assert calls and calls[-1]["tool"] == "ticketctl" and calls[-1]["exit_code"] == 0


TOKEN = "tok-5f2a9c71e0b84d36"


@pytest.mark.parametrize("path", ["created", "unreadable"])
def test_no_credential_reaches_the_audit_the_log_or_the_output(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The client holds the token (``credential_env``); ticketctl's own noise must not travel."""
    e = Env(
        tmp_path,
        extra_config={"credential_env": ["TC_FAKE_SCENARIO", "TC_FAKE_PYTHON", "TC_TEST_TOKEN"]},
    )
    e.env["TC_TEST_TOKEN"] = TOKEN
    e.seed()
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    if path == "created":
        e.scenario.add(
            "ticketctl",
            match=["create", "--yes"],
            stdout_json=OK,
            schema=CREATE_SCHEMA,
            stderr=f"debug: using {TOKEN}\n",
        )
    else:
        e.scenario.add(
            "ticketctl",
            match=["create", "--yes"],
            stdout=f"Authorization: Bearer {TOKEN}",
            stderr=f"debug: using {TOKEN}\n",
            exit=1,
        )
    code, out, err = go(e, "--json")
    assert code == (0 if path == "created" else 12)
    assert TOKEN not in out + err
    for name, raw in state_files(e).items():
        assert TOKEN.encode() not in raw, name
    assert TOKEN not in json.dumps(json.loads(out))  # details and every other member


# --- the second question (escalation) --------------------------------------------------------

ESCALATED_DETAILS = {
    "escalated_hooks": ["review-hook", "other-hook"],
    "decision_ids": ["dec-1", "dec-2"],
    "hook_stderr": "needs a person \x1b[31mto look",
}
OVERRIDE = "A hook asked for review. Override and create? [y/N]"


def escalated_env(
    tmp_path: Path,
    *,
    second: str = "ok",
    details: dict[str, Any] | None = None,
    again: bool = False,
    plan: dict[str, object] | None = None,
) -> Env:
    e = Env(tmp_path)
    if again:
        e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
        e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    else:
        e.seed()
        e.plan(plan, times=None)
    shown = ESCALATED_DETAILS if details is None else details
    e.scenario.add(
        "ticketctl",
        match=["create", "--yes"],
        forbid=["--override-escalation"],
        stdout=json.dumps(envelope("escalated", details=shown)),
        exit=13,
        times=1,
    )
    if second == "ok":
        e.scenario.add(
            "ticketctl",
            match=["create", "--yes", "--override-escalation"],
            stdout_json=OK,
            schema=CREATE_SCHEMA,
        )
    else:
        e.scenario.add(
            "ticketctl",
            match=["create", "--yes", "--override-escalation"],
            stdout=json.dumps(envelope("escalated", details=shown)),
            exit=13,
        )
    return e


def start(
    pty: Pty, env: Env, *extra: str, rows: int = 24, cols: int = 80, draft: str = D0[:12]
) -> PtySession:
    argv = [sys.executable, "-m", "ticket_create", *env.argv(*extra, draft=draft)]
    return pty(argv, rows=rows, cols=cols, env=env.env, timeout=30.0)


def tap(s: PtySession) -> bytearray:
    """Every byte the program wrote, so a test can count how often a question was asked."""
    fed = bytearray()
    feed = s.emulator.feed

    def tapped(data: bytes) -> Any:
        fed.extend(data)
        return feed(data)

    s.emulator.feed = tapped  # type: ignore[method-assign]
    return fed


def say_yes_to_the_plan(s: PtySession) -> None:
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    s.wait_for(OVERRIDE)


def test_escalation_shows_the_hooks_and_the_reason_then_yes_overrides(
    pty: Pty, tmp_path: Path
) -> None:
    e = escalated_env(tmp_path)
    s = start(pty, e)
    say_yes_to_the_plan(s)
    assert '"review-hook"' in s.screen and "needs a person" in s.screen
    assert "\x1b[31m" not in s.screen
    s.line("y")
    assert s.wait_exit() == 0
    first, second = writes(e)
    assert "--override-escalation=ticketctl" not in first
    assert "--override-escalation=ticketctl" in second
    assert second.count("--decision-id=dec-1") == 1 and "--decision-id=dec-2" in second
    assert [a for a in first if a.startswith("--dedupe-key")] == [
        a for a in second if a.startswith("--dedupe-key")
    ]
    assert attempts(e) == [("failed", 0), ("created", 0)]
    attempted = [r for r in audit_records(e) if r["phase"] == "attempted"]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None, "ticketctl"]
    assert attempted[1]["decision_id"] == ["dec-1", "dec-2"]
    assert attempted[0]["attempt_id"] != attempted[1]["attempt_id"]
    assert [r["result"]["outcome"] for r in audit_records(e) if r["phase"] == "outcome"] == [
        "failed",
        "created",
    ]
    assert lease_count(e) == 0


@pytest.mark.parametrize("typed", ["n", "", "yy", "accept", "x"])
def test_escalation_declined_exits_13_and_keeps_the_draft(
    pty: Pty, tmp_path: Path, typed: str
) -> None:
    e = escalated_env(tmp_path)
    s = start(pty, e)
    say_yes_to_the_plan(s)
    s.line(typed)
    assert s.wait_exit() == 13
    assert len(writes(e)) == 1
    row = e.row()
    assert row.status == "ready" and row.created_key is None
    assert attempts(e) == [("failed", 0)]
    assert lease_count(e) == 0


def test_escalation_does_not_loop(pty: Pty, tmp_path: Path) -> None:
    e = escalated_env(tmp_path, second="escalated")
    s = start(pty, e)
    fed = tap(s)
    say_yes_to_the_plan(s)
    s.line("y")
    assert s.wait_exit() == 13
    assert len(writes(e)) == 2  # one override, never a third call
    assert fed.count(OVERRIDE.encode()) == 1  # and no second question to answer y to
    assert attempts(e) == [("failed", 0), ("failed", 0)]


LONG_REASON = "\n".join(f"the hook says line {i} of a long reason" for i in range(120))
MANY_HOOKS = [f"a-rather-long-hook-name-number-{i:02}" for i in range(20)]


def test_y_is_refused_when_the_reason_is_cut(pty: Pty, tmp_path: Path) -> None:
    e = escalated_env(tmp_path, details={**ESCALATED_DETAILS, "hook_stderr": LONG_REASON})
    s = start(pty, e)
    say_yes_to_the_plan(s)
    assert "more characters; sha256" in s.screen  # the reason did not fit
    s.line("y")
    assert s.wait_exit() == 13
    assert len(writes(e)) == 1  # no second write
    assert attempts(e) == [("failed", 0)] and e.row().status == "ready"


def test_y_is_refused_when_the_layout_is_refused(pty: Pty, tmp_path: Path) -> None:
    """The plan screen still fits, the second screen (a long reason and long hook list) does not."""
    e = escalated_env(
        tmp_path,
        details={**ESCALATED_DETAILS, "escalated_hooks": MANY_HOOKS, "hook_stderr": LONG_REASON},
        plan=plan_doc(description="Stored body"),  # one row of body: the plan screen needs less
    )
    s = start(pty, e, rows=ROWS_THAT_REFUSE_THE_SECOND_SCREEN)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    s.wait_for("terminal too small")
    assert OVERRIDE not in s.screen  # the closed refused line offers only e and cancel
    s.line("y")
    assert s.wait_exit() == 13
    assert len(writes(e)) == 1
    assert attempts(e) == [("failed", 0)] and e.row().status == "ready"


ROWS_THAT_REFUSE_THE_SECOND_SCREEN = 15


def test_a_resize_between_the_draw_and_the_answer_drops_the_answer(
    pty: Pty, tmp_path: Path
) -> None:
    e = escalated_env(tmp_path)
    s = start(pty, e)
    fed = tap(s)
    say_yes_to_the_plan(s)
    assert fed.count(OVERRIDE.encode()) == 1
    s.resize(24, 100)
    s.line("y")  # typed for the old size: dropped, the screen is drawn again
    s.wait_for(lambda _em: fed.count(OVERRIDE.encode()) == 2)
    assert len(writes(e)) == 1
    s.line("y")  # the answer for the size the human now sees
    assert s.wait_exit() == 0
    assert len(writes(e)) == 2 and attempts(e) == [("failed", 0), ("created", 0)]


def test_the_calls_decision_ids_come_first_and_only_on_the_override_attempt_extras(
    pty: Pty, tmp_path: Path
) -> None:
    e = escalated_env(tmp_path)
    own = [f"own-{i:02}" for i in range(1, 16)]
    s = start(pty, e, *[f"--decision-id={d}" for d in own])
    say_yes_to_the_plan(s)
    s.line("y")
    assert s.wait_exit() == 0
    attempted = [r for r in audit_records(e) if r["phase"] == "attempted"]
    outcomes = [r for r in audit_records(e) if r["phase"] == "outcome"]
    assert len(attempted) == len(outcomes) == 2
    # the first attempt carries the call's own ids only; ticketctl's ids join the override attempt
    assert attempted[0]["decision_id"] == outcomes[0]["decision_id"] == own
    capped = [*own, "dec-1"]  # 15 own + dec-1 = 16; dec-2 does not fit
    assert attempted[1]["decision_id"] == outcomes[1]["decision_id"] == capped
    assert len(capped) == 16


def test_again_with_an_escalation_raises_the_generation_once_and_keeps_the_key(
    pty: Pty, tmp_path: Path
) -> None:
    e = escalated_env(tmp_path, again=True)
    s = start(pty, e, "--again")
    say_yes_to_the_plan(s)
    s.line("y")
    assert s.wait_exit() == 0
    first, second = writes(e)
    assert f"--dedupe-key={KEY0}:1" in first and f"--dedupe-key={KEY0}:1" in second
    row = e.row()
    assert row.generation == 1 and row.status == "created" and row.created_key == KEY
    assert [(a.generation, a.key, a.outcome) for a in row.attempts] == [
        (1, f"{KEY0}:1", "failed"),
        (1, f"{KEY0}:1", "created"),
    ]


def test_a_killed_process_after_t10_leaves_the_attempt_unknown(pty: Pty, tmp_path: Path) -> None:
    e = Env(tmp_path)
    e.seed()
    e.plan(times=None)
    e.scenario.add(
        "ticketctl",
        match=["create", "--yes"],
        stdout_json=OK,
        schema=CREATE_SCHEMA,
        delay=2.0,  # long enough to be killed during the call, short enough to end by itself
    )
    s = start(pty, e)
    try:
        s.wait_for("Create this ticket? [y/N]")
        s.line("y")
        deadline = time.monotonic() + 20
        while not writes(e) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert writes(e)
        s.send_signal(signal.SIGKILL)  # the process group of the child this test started
        s.wait_exit()
    finally:
        wait_for_the_fake(e)
    row = e.row()
    assert row.status == "unknown" and attempts(e) == [("unknown", 0)]
    assert pairs(e) == [("attempted", "create", "attempted")]  # no outcome: the call was killed
    # pointers for the leftovers: the lease row is taken over by the next call
    with open_store(e.env) as store:
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 1


def wait_for_the_fake(e: Env) -> None:
    """Wait (bounded) until the fake ticketctl the call started has ended by itself.

    The fake ends after its scripted delay; the recorded pid is checked against /proc first, so
    a pid that now belongs to another process is never waited for. Nothing is signaled.
    """
    for call in e.scenario.calls("ticketctl"):
        if call["argv"][:2] != ["create", "--yes"]:
            continue
        cmdline = Path(f"/proc/{int(call['pid'])}/cmdline")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                parts = cmdline.read_bytes().split(b"\0")
            except OSError:
                break  # it has ended
            if not any(p.endswith(b"fakebin/_fake.py") for p in parts) or b"--yes" not in parts:
                break  # the pid belongs to something else now (or is a zombie: empty)
            time.sleep(0.05)
        else:
            raise AssertionError(f"the fake ticketctl (pid {cmdline.parent.name}) did not end")


KILL_BEFORE_T10 = """\
import os, sys, time
from pathlib import Path
from ticket_create import transitions
from ticket_create.cli import main

marker, real = Path(sys.argv[1]), transitions.apply


def apply(conn, draft_id, tid, **kw):
    if tid == "T10":
        marker.write_text(str(os.getpid()))
        time.sleep(30)  # bounded: the test kills this process long before
    return real(conn, draft_id, tid, **kw)


transitions.apply = apply
raise SystemExit(main(sys.argv[2:]))
"""


def test_a_process_killed_before_t10_sends_nothing_and_the_next_create_goes_on(
    pty: Pty, tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed()
    e.plan(times=None)
    before = e.row()
    launcher, marker = tmp_path / "launcher.py", tmp_path / "t10.marker"
    launcher.write_text(KILL_BEFORE_T10)
    argv = [sys.executable, str(launcher), str(marker), *e.argv()]
    s = pty(argv, rows=24, cols=80, env=e.env, timeout=30.0)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.05)
    assert marker.read_text() == str(s.pid)  # stopped at T10, in the process this test started
    s.send_signal(signal.SIGKILL)  # the process group this test started: the launcher alone
    s.wait_exit()
    # the draft is unchanged, the attempted record has no outcome, nothing was sent
    assert e.row() == before and e.row().attempts == ()
    assert pairs(e) == [("attempted", "create", "attempted")]
    assert writes(e) == []
    [orphan] = audit_records(e)
    # the next create takes the stale lease over and writes the ticket from the unchanged draft
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_ok(e)
    code, out, _ = go(e)
    assert code == 0 and KEY in out
    assert attempts(e) == [("created", 0)] and e.row().status == "created"
    assert pairs(e) == [
        ("attempted", "create", "attempted"),  # the killed call's record stays unpaired
        ("attempted", "create", "attempted"),
        ("outcome", "create", "created"),
    ]
    assert audit_records(e)[1]["attempt_id"] != orphan["attempt_id"]
    assert lease_count(e) == 0


# --- more of the write step's rules ---------------------------------------------------------


def test_a_stored_draft_that_differs_from_the_plan_exits_1_before_any_record(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interactive(self: Review, tty: Tty) -> Approved:
        planned = self.plan()
        drafts.update_draft(self.store.conn, D0, {"title": "Changed after the plan"})
        return Approved(planned, HASH1, self.actor, False)

    monkeypatch.setattr(Review, "interactive", interactive)
    answer_ok(env)
    code, out, _ = go(env, "--json")
    assert code == 1 and json.loads(out)["error"]["code"] == "internal"
    assert audit_records(env) == [] and writes(env) == []
    row = env.row()
    assert row.title == "Changed after the plan" and row.status == "ready" and row.attempts == ()


def test_again_with_a_definite_failure_keeps_the_new_generation(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_fail(e, 12, "rejected")
    code, _, _ = go(e, "--again")
    assert code == 12
    row = e.row()
    assert (row.generation, row.created_key) == (1, None)  # the old ticket is forgotten (T10)
    assert row.status == "ready"
    assert [(a.generation, a.outcome) for a in row.attempts] == [(1, "failed")]
    assert len(writes(e)) == 1


def test_again_without_sprint_resets_the_sprint_of_the_new_generation(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(
        status="created",
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", step="done"),
    )
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_ok(e)
    code, _, _ = go(e, "--again")
    assert code == 0
    assert e.row().sprint == drafts.Sprint()  # no selector, step none: nothing to add to a sprint


def test_an_ambiguous_answer_exits_21_with_the_candidates(env: Env) -> None:
    answer_fail(env, 21, "ambiguous_site", details={"candidates": ["main", "other"]})
    code, out, _ = go(env, "--json")
    assert code == 21
    error = json.loads(out)["error"]
    assert (error["code"], error["details"]["candidates"]) == ("ambiguous", ["main", "other"])
    assert attempts(env) == [("failed", 0)]
    assert audit_records(env)[-1]["result"]["code"] == "ambiguous"


def test_an_ambiguous_answer_lists_the_candidates_in_text_mode(env: Env) -> None:
    answer_fail(env, 21, "ambiguous_site", details={"candidates": ["main", "other"]})
    code, _, err = go(env)
    assert code == 21
    assert "candidate: main" in err and "candidate: other" in err


def test_a_rejected_answer_on_labels_names_the_dedupe_label(env: Env) -> None:
    answer_fail(env, 12, "rejected", details={"field_errors": {"labels": "not allowed"}})
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert error["code"] == "lower_failed"
    assert "dedupe label" in error["message"] and "ticketctl directly" in error["message"]
    assert attempts(env) == [("failed", 0)] and env.row().status == "ready"


def test_the_log_records_the_state_changes_and_the_call_of_a_create(env: Env) -> None:
    answer_ok(env)
    assert go(env)[0] == 0
    states = [(e["from"], e["to"], e["reason"]) for e in log_events(env, "draft_state")]
    assert ("ready", "unknown", "create_started") in states
    assert ("unknown", "created", "created") in states
    [call] = [e for e in log_events(env, "lower_call") if e.get("call") == "create"]
    assert call["tool"] == "ticketctl" and call["exit_code"] == 0 and call["draft_id"] == D0
    assert isinstance(call["duration_ms"], int)


def test_the_log_records_a_failed_create_state_change(env: Env) -> None:
    answer_fail(env, 12, "rejected")
    assert go(env)[0] == 12
    states = [(e["from"], e["to"], e["reason"]) for e in log_events(env, "draft_state")]
    assert ("ready", "unknown", "create_started") in states
    assert ("unknown", "ready", "create_failed") in states
    [call] = [e for e in log_events(env, "lower_call") if e.get("call") == "create"]
    assert call["exit_code"] == 12
