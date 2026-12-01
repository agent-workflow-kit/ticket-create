"""``create``'s finish step, signals and exit-code rule (issue #36).

The write itself belongs to issue #37, so these tests stand in for it: ``create.write_step`` is
replaced by a function that drives the same ``CreateCall`` API the real write will use
(``open_write``, ``mark_sent``, ``answer``, ``end_write``, ``attempt_made``). Everything else runs
for real: the gate, the plan round (fake ticketctl), the lease, the work directory, the audit and
log files, the ``post-create`` hook (``tests/hook_probe.py``) and ``cli.main``'s output.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.hook_probe import HOOK_VARS
from tests.test_hooks import PROBE, runs
from ticket_create import audit, cli, create, finish, hooks, log
from ticket_create.create import Approved, Cancelled, Review
from ticket_create.errors import CliError
from ticket_create.finish import AttemptFacts, CreateCall, OpenRecord, Parts
from ticket_create.runtime import Outcome
from ticket_create.state import open_store
from ticket_create.terminal import SignalExit, Tty

from .create_support import D0, Env

KEY = "PROJ-12"
SIGNALS = [
    (signal.SIGINT, 130),
    (signal.SIGHUP, 129),
    (signal.SIGTERM, 143),
]
Write = Callable[[CreateCall, Review, Approved], Outcome]


class _Unhandled(BaseException):
    """What a signal raises where the command had no handler installed (the test survives)."""


@pytest.fixture(autouse=True)
def guarded_signals() -> Iterator[None]:
    """A signal outside the command's own handlers raises instead of ending the test run."""

    def boom(signum: int, frame: object) -> None:
        raise _Unhandled

    old = {s: signal.signal(s, boom) for s, _ in SIGNALS}
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


@pytest.fixture
def pty_tty() -> Iterator[Tty]:
    master, slave = os.openpty()
    tty = Tty(slave)
    try:
        yield tty
    finally:
        tty.close()  # the command closes it too; close is idempotent
        os.close(master)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    d = tmp_path / "probe"
    d.mkdir()
    return d


def make_env(tmp_path: Path, out: Path | None = None) -> Env:
    extra: dict[str, object] = {}
    if out is not None:
        cmd = shlex.join([sys.executable, str(PROBE), str(out)])
        extra["hooks"] = {"post-create": [{"cmd": cmd}]}
    env = Env(tmp_path, extra_config=extra)
    env.seed()
    env.plan(times=None)
    return env


@pytest.fixture
def env(tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = make_env(tmp_path, out)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    return e


# --- helpers that stand in for the prompt and the write -------------------------------------


def approve(monkeypatch: pytest.MonkeyPatch) -> None:
    """The human says yes to the first plan."""

    def interactive(self: Review, tty: Tty) -> Approved:
        planned = self.plan()
        self.save_overrides()
        assert planned.plan is not None
        return Approved(planned, planned.plan.plan_sha256, self.actor, False)

    monkeypatch.setattr(Review, "interactive", interactive)


def write_with(monkeypatch: pytest.MonkeyPatch, fn: Write) -> None:
    approve(monkeypatch)
    monkeypatch.setattr(create, "write_step", fn)


def open_create(call: CreateCall, approved: Approved) -> OpenRecord:
    p = approved.planned
    return call.open_write(
        "create",
        f"{p.draft.site}/{p.draft.project}",
        {
            "draft_id": D0,
            "dedupe_key": p.dedupe_key,
            "plan_sha256": approved.plan_sha256,
            "origin": "interactive",
        },
    )


def facts(approved: Approved, outcome: str, key: str | None = None) -> AttemptFacts:
    return AttemptFacts(
        outcome=outcome,
        n=1,
        plan_sha256=approved.plan_sha256,
        dedupe_key=approved.planned.dedupe_key,
        key=key,
    )


def created(outcome: str = "created") -> Write:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        call.attempt_made(facts(approved, outcome, KEY))
        call.answer(rec, outcome, key=KEY, reused=outcome == "reused")
        call.ticket_key = KEY
        return Outcome(result={"ok": True}, text=f"{KEY}\n")

    return write


def audit_records(env: Env) -> list[dict[str, Any]]:
    return list(audit.read(env.state_home / "ticket-create").records)


def log_events(env: Env, event: str) -> list[dict[str, Any]]:
    return [r for r in log.read(env.state_home / "ticket-create").records if r["event"] == event]


def lease_count(env: Env) -> int:
    with open_store(env.env) as store:
        return store.conn.execute("SELECT count(*) FROM lease").fetchone()[0]


def tmp_entries(env: Env) -> list[Path]:
    return list((env.state_home / "ticket-create" / "tmp").iterdir())


def assert_clean(env: Env) -> None:
    """The work directory is gone and the lease released."""
    assert tmp_entries(env) == []
    assert lease_count(env) == 0


def pairs(env: Env) -> list[tuple[str, str, str | None]]:
    """(phase, action, outcome) of every audit record, in order."""
    return [
        (r["phase"], r["action"], (r["result"] or {}).get("outcome")) for r in audit_records(env)
    ]


def remember_log(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every signal number the call's deferral handler (or a noted exception) remembered."""
    seen: list[int] = []
    remember = CreateCall._remember

    def spy(self: CreateCall, signum: int, frame: object) -> None:
        seen.append(signum)
        remember(self, signum, None)

    monkeypatch.setattr(CreateCall, "_remember", spy)
    return seen


def hook_payloads(out: Path) -> list[dict[str, Any]]:
    return [json.loads(r["stdin"]) for r in runs(out)]


# --- one finish-step test per exit ----------------------------------------------------------


def test_created_exits_zero_pairs_the_audit_and_runs_post_create_once(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    write_with(monkeypatch, created())
    result = tmp_path / "result.json"
    code, stdout, _ = env.run("--result-file", str(result), human=True)
    assert code == 0 and stdout == f"{KEY}\n"
    assert json.loads(result.read_text()) == {"ok": True}
    assert pairs(env) == [("attempted", "create", "attempted"), ("outcome", "create", "created")]
    [attempted, outcome] = audit_records(env)
    assert attempted["attempt_id"] == outcome["attempt_id"] is not None
    assert outcome["result"]["key"] == KEY and outcome["actor"] == "human:tester"
    [payload] = hook_payloads(out)
    golden.validator("hooks/post-create.json").validate(payload)
    assert payload["result"] == "created" and payload["key"] == KEY
    assert payload["attempt"] == {"n": 1, "plan_sha256": outcome["inputs"]["plan_sha256"]}
    assert payload["dedupe_key"] == outcome["inputs"]["dedupe_key"]
    assert payload["sprint_step"] == "none" and payload["object_id"] == D0
    assert set(runs(out)[0]["hook_vars"]) == set(HOOK_VARS)
    assert_clean(env)


def test_reused_runs_post_create_with_reused(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_with(monkeypatch, created("reused"))
    code, _, _ = env.run(human=True)
    assert code == 0
    assert pairs(env)[-1] == ("outcome", "create", "reused")
    assert audit_records(env)[-1]["result"]["reused"] is True
    assert hook_payloads(out)[0]["result"] == "reused"
    assert_clean(env)


def test_partial_reports_the_key_and_post_create_says_partial(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        call.attempt_made(facts(approved, "created", KEY))
        call.answer(rec, "created", key=KEY)
        call.ticket_key = KEY
        sprint = call.open_write("sprint_add", "main/PROJ", {"draft_id": D0})
        call.sprint_ran = True
        call.mark_sent(sprint)
        call.answer(sprint, "failed", code="sprint_closed")
        call.sprint_step = "failed"
        raise CliError("partial", "the ticket exists", details={"key": KEY, "step": "sprint"})

    write_with(monkeypatch, write)
    code, _, err = env.run(human=True)
    assert code == 12 and "the ticket exists" in err
    assert pairs(env) == [
        ("attempted", "create", "attempted"),
        ("attempted", "sprint_add", "attempted"),
        ("outcome", "create", "created"),
        ("outcome", "sprint_add", "failed"),
    ]
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"
    assert payload["key"] == KEY
    assert_clean(env)


def test_failed_definite_answer_post_create_says_failed(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        call.attempt_made(facts(approved, "failed"))
        call.answer(rec, "failed", code="rejected")
        call.end_write(rec)
        raise CliError("lower_failed", "the site refused it")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 12
    assert pairs(env)[-1] == ("outcome", "create", "failed")
    assert audit_records(env)[-1]["result"]["code"] == "rejected"
    [payload] = hook_payloads(out)
    assert payload["result"] == "failed" and payload["key"] is None
    assert_clean(env)


def test_unknown_keeps_the_attempt_unknown_in_the_audit(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        call.attempt_made(facts(approved, "unknown"))  # no answer was read
        raise CliError("outcome_unknown", "the outcome of the write is not known")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 12
    assert pairs(env)[-1] == ("outcome", "create", "unknown")
    [payload] = hook_payloads(out)
    assert payload["result"] == "unknown"
    assert_clean(env)


def test_declined_runs_no_hook_and_writes_no_audit(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Review, "interactive", lambda self, tty: Cancelled(self.plan()))
    code, _, _ = env.run(human=True)
    assert code == 20
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


def test_blocked_runs_no_hook_and_writes_no_audit(
    tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(
        tmp_path,
        extra_config={
            "hooks": {"post-create": [{"cmd": shlex.join([sys.executable, str(PROBE), str(out)])}]}
        },
    )
    e.seed()
    e.fail(22, "invalid_request", reason="empty_body", times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    monkeypatch.setattr(Review, "interactive", lambda self, tty: Cancelled(self.plan()))
    code, _, _ = e.run(human=True)
    assert code == 22
    assert runs(out) == [] and audit_records(e) == []
    assert_clean(e)


def test_needs_human_runs_no_hook_and_writes_no_audit(env: Env, out: Path) -> None:
    code, _, _ = env.run(human=False)
    assert code == 13
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


def test_dry_run_runs_no_hook_and_writes_no_audit(env: Env, out: Path) -> None:
    code, _, _ = env.run("--dry-run")
    assert code == 0
    assert runs(out) == [] and audit_records(env) == []
    assert tmp_entries(env) == []


def test_a_pre_write_error_runs_no_hook(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        raise CliError("refused", "files changed", reason="declined")  # before any attempted

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 20
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


def test_ctrl_c_at_the_prompt_exits_130_and_changes_nothing(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interactive(self: Review, tty: Tty) -> Approved:
        self.plan()
        raise SignalExit(130, signal.SIGINT)

    monkeypatch.setattr(Review, "interactive", interactive)
    code, stdout, stderr = env.run("--json", human=True)
    assert code == 130 and stdout == "" and stderr == ""
    assert runs(out) == [] and audit_records(env) == []
    assert env.row().status == "ready"
    assert_clean(env)


def test_an_internal_error_exits_1_and_still_cleans_up(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interactive(self: Review, tty: Tty) -> Approved:
        self.plan()
        raise RuntimeError("secret provider text")

    monkeypatch.setattr(Review, "interactive", interactive)
    code, _, err = env.run(human=True)
    assert code == 1 and "secret provider text" not in err
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


def test_an_internal_error_after_the_write_started_is_an_unknown_outcome(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        raise RuntimeError("bug")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 12  # a write may have landed: outcome_unknown, never a plain internal error
    assert pairs(env)[-1] == ("outcome", "create", "unknown")
    assert hook_payloads(out)[0]["result"] == "unknown"
    assert_clean(env)


def test_the_command_event_is_logged_with_the_final_code(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_with(monkeypatch, created())
    env.run(human=True)
    [event] = log_events(env, "command")
    assert event["command"] == "create" and event["exit_code"] == 0 and event["draft_id"] == D0


# --- the attempted record is closed with what is known ---------------------------------------


def test_a_record_whose_call_never_started_closes_as_failed_not_sent(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.end_write(rec)  # a refused transaction: nothing was sent
        raise CliError("unavailable", "the lease was lost", reason="locked")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 12
    last = audit_records(env)[-1]
    assert (last["result"]["outcome"], last["result"]["code"]) == ("failed", "not_sent")
    assert hook_payloads(out)[0]["result"] == "failed"
    assert_clean(env)


def test_an_audit_record_the_shapes_refuse_never_stops_the_finish(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        call.answer(rec, "created", key="not a\nkey")  # provider text: the audit shape refuses it
        call.attempt_made(facts(approved, "created", "PROJ-1"))
        return Outcome(result={"ok": True})

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 0
    assert len(hook_payloads(out)) == 1  # the hook still ran, once
    assert_clean(env)


def test_a_failed_attempted_write_starts_nothing(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: audit.AuditWriter, entry: audit.AuditEntry) -> dict[str, Any]:
        raise audit.AuditWriteError("audit.jsonl", "disk full")

    monkeypatch.setattr(audit.AuditWriter, "append", broken)

    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        try:
            open_create(call, approved)
        except audit.AuditWriteError:
            raise CliError("internal", "the audit record could not be written") from None
        raise AssertionError("not reached")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 1
    assert runs(out) == []  # no record was opened, so no post-create
    assert_clean(env)


# --- the exit-code rule ---------------------------------------------------------------------


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_in_the_write_window_never_changes_a_created_exit(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        signal.raise_signal(sig)  # after the attempted record, before the call
        call.mark_sent(rec)
        signal.raise_signal(sig)  # while the call runs
        call.attempt_made(facts(approved, "created", KEY))
        call.answer(rec, "created", key=KEY)
        call.ticket_key = KEY
        return Outcome(result={"ok": True}, text=f"{KEY}\n")

    write_with(monkeypatch, write)
    code, stdout, _ = env.run(human=True)
    assert code == 0 and stdout == f"{KEY}\n"  # the write's code, never 130, 129 or 143
    assert pairs(env)[-1] == ("outcome", "create", "created")
    assert hook_payloads(out)[0]["result"] == "created"
    assert_clean(env)


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_in_the_write_window_keeps_an_unknown_write_exit(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        call.mark_sent(rec)
        signal.raise_signal(sig)
        raise CliError("outcome_unknown", "the outcome of the write is not known")

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == 12  # never 130, 129 or 143: a write may have landed
    assert pairs(env)[-1] == ("outcome", "create", "unknown")
    assert_clean(env)


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_before_the_call_started_gives_the_signal_code_at_end_write(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        signal.raise_signal(sig)  # remembered, not raised
        call.end_write(rec)  # nothing was sent: the signal works again, at once
        raise AssertionError("end_write must raise the remembered signal")

    write_with(monkeypatch, write)
    code, stdout, stderr = env.run("--json", human=True)
    assert code == expected and stdout == "" and stderr == ""
    assert pairs(env)[-1] == ("outcome", "create", "failed")
    assert audit_records(env)[-1]["result"]["code"] == "not_sent"
    assert_clean(env)


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_while_nothing_may_have_landed_gives_the_signal_code(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        open_create(call, approved)
        signal.raise_signal(sig)
        raise CliError("lower_failed", "refused", details={})  # a step's own exit, nothing sent

    write_with(monkeypatch, write)
    code, _, _ = env.run(human=True)
    assert code == expected  # the remembered signal wins over the step's own exit
    assert_clean(env)


# --- signals at the prompt, in the editor and during post-create -----------------------------


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_at_the_prompt_exits_with_its_code_and_cleans_up(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def answer(tty: Tty, question: str) -> str | None:
        signal.raise_signal(sig)
        raise AssertionError("the handler must raise")

    monkeypatch.setattr(create, "read_answer", answer)
    code, stdout, stderr = env.run("--json", human=True)
    assert code == expected and stdout == "" and stderr == ""
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_in_the_editor_exits_with_its_code_and_cleans_up(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    monkeypatch.setattr(create, "read_answer", lambda tty, question: "e")

    def editor(*a: object, **k: object) -> object:
        signal.raise_signal(sig)
        raise AssertionError("the handler must raise")

    monkeypatch.setattr(create, "edit_text", editor)
    code, _, _ = env.run(human=True)
    assert code == expected
    assert runs(out) == [] and audit_records(env) == []
    assert_clean(env)


@pytest.mark.parametrize("sig", [s for s, _ in SIGNALS])
def test_two_signals_during_post_create_skip_neither_the_release_nor_the_result_file(
    env: Env,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    write_with(monkeypatch, created())
    remembered = remember_log(monkeypatch)
    post = hooks.HookRunner.post

    def interrupted(self: hooks.HookRunner, name: str, object_id: str, fields: Any) -> None:
        assert lease_count(env) == 1  # the lease is held while the hook runs
        signal.raise_signal(sig)
        signal.raise_signal(signal.SIGINT)
        post(self, name, object_id, fields)

    monkeypatch.setattr(hooks.HookRunner, "post", interrupted)
    result = tmp_path / "result.json"
    code, stdout, _ = env.run("--result-file", str(result), human=True)
    assert code == 0  # a created ticket exits with the write's code
    assert remembered == [sig, signal.SIGINT]  # both reached the deferral and neither was raised
    assert json.loads(result.read_text()) == {"ok": True}
    assert len(runs(out)) == 1
    assert_clean(env)


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_raised_out_of_post_create_still_releases_and_writes_the_result(
    env: Env,
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sig: signal.Signals,
    expected: int,
) -> None:
    remembered = remember_log(monkeypatch)
    """The hook runner kills the hook's group and re-raises the signal (hooks.py)."""
    write_with(monkeypatch, created())

    def raising(self: hooks.HookRunner, name: str, object_id: str, fields: Any) -> None:
        raise SignalExit(expected, sig)

    monkeypatch.setattr(hooks.HookRunner, "post", raising)
    result = tmp_path / "result.json"
    code, _, _ = env.run("--result-file", str(result), human=True)
    assert code == 0
    assert remembered == [sig]  # the exception was noted, not acted on
    assert json.loads(result.read_text()) == {"ok": True}
    assert_clean(env)


def test_real_signals_while_a_slow_hook_runs_end_neither_the_hook_nor_the_finish(
    tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = shlex.join([sys.executable, str(PROBE), str(out), "sleep=1"])
    e = Env(tmp_path, extra_config={"hooks": {"post-create": [{"cmd": cmd}]}})
    e.seed()
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    write_with(monkeypatch, created())
    remembered = remember_log(monkeypatch)
    post = hooks.HookRunner.post
    sent = threading.Event()
    started = threading.Event()

    def send() -> None:
        # the hook wrote its marker file, so it is running: signal this process only
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not list(out.glob("*.json")):
            time.sleep(0.02)
        started.set()
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)
        sent.set()

    def during(self: hooks.HookRunner, name: str, object_id: str, fields: Any) -> None:
        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        try:
            post(self, name, object_id, fields)
        finally:
            sender.join(10)

    monkeypatch.setattr(hooks.HookRunner, "post", during)
    code, stdout, _ = e.run(human=True)
    assert started.is_set() and sent.is_set()
    assert sorted(remembered) == [signal.SIGINT, signal.SIGTERM]  # both landed while the hook ran
    assert code == 0 and stdout == f"{KEY}\n"
    assert len(runs(out)) == 1
    [event] = log_events(e, "hook_result")
    assert event["exit_code"] == 0 and event["timed_out"] is False  # it ran to its end
    assert_clean(e)


def test_a_post_create_hook_that_fails_is_only_logged(
    tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = shlex.join([sys.executable, str(PROBE), str(out), "exit=3"])
    e = Env(tmp_path, extra_config={"hooks": {"post-create": [{"cmd": cmd}]}})
    e.seed()
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    write_with(monkeypatch, created())
    code, _, _ = e.run(human=True)
    assert code == 0
    [event] = log_events(e, "hook_result")
    assert event["hook"] == "post-create" and event["exit_code"] == 3
    assert_clean(e)


# --- the signal handlers are put back and the unit rules -------------------------------------


def test_the_previous_handlers_come_back_after_the_call(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_with(monkeypatch, created())
    before = {s: signal.getsignal(s) for s, _ in SIGNALS}
    env.run(human=True)
    assert {s: signal.getsignal(s) for s, _ in SIGNALS} == before


def _call() -> CreateCall:
    return CreateCall(actor="human:tester", decision_ids=())


@pytest.mark.parametrize(
    ("last", "ran", "step", "accepted", "expected"),
    [
        ("created", False, None, False, "created"),
        ("reused", False, None, False, "reused"),
        ("created", True, "failed", False, "partial"),
        ("reused", True, "failed", False, "partial"),
        ("created", True, "done", False, "created"),
        ("failed", False, None, False, "failed"),
        ("unknown", False, None, False, "unknown"),
        ("unknown", True, "failed", False, "unknown"),
        (None, True, "done", False, "created"),  # a sprint-only run
        (None, True, "failed", False, "partial"),
        (None, False, None, True, "reused"),  # accept
        (None, True, "failed", True, "partial"),
        (None, False, None, False, "failed"),  # an attempted record and no attempt
    ],
)
def test_post_create_result_table(
    last: str | None, ran: bool, step: str | None, accepted: bool, expected: str
) -> None:
    call = _call()
    if last is not None:
        call.attempt_made(AttemptFacts(last, 1, "a" * 64, "ticket-create:" + D0))
    call.sprint_ran, call.sprint_step, call.accepted = ran, step, accepted
    assert call.post_create_result() == expected


def test_the_payload_fields_are_exactly_the_closed_set() -> None:
    call = _call()
    call.site, call.project, call.draft_id = "main", "PROJ", D0
    call.attempt_made(AttemptFacts("created", 2, "b" * 64, "ticket-create:" + D0 + ":1", KEY))
    fields = call.post_create_fields()
    payload = hooks.build_payload("post-create", D0, fields)  # raises on any other field set
    golden.validator("hooks/post-create.json").validate(payload)
    assert fields["attempt"] == {"n": 2, "plan_sha256": "b" * 64}
    assert fields["key"] == KEY


def test_the_payload_of_a_sprint_only_run_has_a_null_attempt() -> None:
    call = _call()
    call.site, call.project, call.draft_id, call.ticket_key = "main", "PROJ", D0, KEY
    call.sprint_ran, call.sprint_step = True, "done"
    fields = call.post_create_fields()
    assert fields["attempt"] is None and fields["dedupe_key"] is None
    assert fields["sprint_step"] == "done" and fields["result"] == "created"


def test_final_exit_prefers_the_write_whenever_one_may_have_landed() -> None:
    call = _call()
    call.exit = CliError("outcome_unknown", "x")
    call.pending_signal = signal.SIGTERM
    assert isinstance(call.final_exit(), SignalExit) and call.final_code() == 143
    call.records.append(
        OpenRecord("id", "create", "main/PROJ", {}, may_have_landed=True)  # a write may have landed
    )
    assert isinstance(call.final_exit(), CliError) and call.final_code() == 12


def test_a_signal_exit_after_a_landed_write_is_an_unknown_outcome() -> None:
    call = _call()
    call.records.append(OpenRecord("id", "create", "main/PROJ", {}, may_have_landed=True))
    call.exit = SignalExit(143, signal.SIGTERM)
    final = call.final_exit()
    assert isinstance(final, CliError) and final.code == "outcome_unknown"


# --- the deferral lasts until the output and the result file are written ------------------------


@pytest.mark.parametrize("sig", [s for s, _ in SIGNALS])
@pytest.mark.parametrize("where", ["result_file", "output", "command_event"])
def test_a_signal_while_the_result_is_reported_keeps_the_exit_the_output_and_the_file(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sig: signal.Signals,
    where: str,
) -> None:
    write_with(monkeypatch, created())
    remembered = remember_log(monkeypatch)

    def signalled(real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*a: Any, **k: Any) -> Any:
            signal.raise_signal(sig)  # the write has landed: this must not change anything
            return real(*a, **k)

        return wrapper

    if where == "result_file":
        monkeypatch.setattr(cli, "write_result_file", signalled(cli.write_result_file))
    elif where == "output":
        monkeypatch.setattr(cli, "_emit", signalled(cli._emit))  # pyright: ignore
    else:
        monkeypatch.setattr(create, "_command_event", signalled(create._command_event))  # pyright: ignore
    result = tmp_path / "result.json"
    code, stdout, _ = env.run("--result-file", str(result), human=True)
    assert remembered == [sig]
    assert code == 0 and stdout == f"{KEY}\n"
    assert json.loads(result.read_text()) == {"ok": True}
    assert_clean(env)


@pytest.mark.parametrize("sig", [s for s, _ in SIGNALS])
def test_a_signal_while_the_deferral_ends_keeps_the_exit_the_output_and_the_file(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sig: signal.Signals
) -> None:
    write_with(monkeypatch, created())
    before = {s: signal.getsignal(s) for s, _ in SIGNALS}
    put_back = finish.put_back

    def signalled(previous: dict[int, Any]) -> None:
        put_back(previous)
        signal.raise_signal(sig)  # whatever handler is installed now must not raise

    monkeypatch.setattr(finish, "put_back", signalled)
    result = tmp_path / "result.json"
    code, stdout, _ = env.run("--result-file", str(result), human=True)
    assert code == 0 and stdout == f"{KEY}\n"
    assert json.loads(result.read_text()) == {"ok": True}
    assert {s: signal.getsignal(s) for s, _ in SIGNALS} == before
    assert_clean(env)


def test_the_deferral_ends_without_reinstalling_any_handler() -> None:
    call = _call()
    before = {s: signal.getsignal(s) for s, _ in SIGNALS}
    call.defer_signals()
    call.forget_deferral()
    assert {s: signal.getsignal(s) for s, _ in SIGNALS} == {s: call._remember for s, _ in SIGNALS}  # pyright: ignore
    for s, handler in before.items():
        signal.signal(s, handler)


def test_the_handlers_come_back_after_an_error_exit_too(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Review, "interactive", lambda self, tty: Cancelled(self.plan()))
    before = {s: signal.getsignal(s) for s, _ in SIGNALS}
    code, _, _ = env.run(human=True)
    assert code == 20
    assert {s: signal.getsignal(s) for s, _ in SIGNALS} == before


def test_a_signal_between_the_finally_and_the_parts_still_runs_the_finish(
    env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(monkeypatch)

    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        open_create(call, approved)
        raise CliError("lower_failed", "refused", details={})  # nothing sent

    monkeypatch.setattr(create, "write_step", write)

    def parts(**kw: Any) -> Parts:
        signal.raise_signal(signal.SIGTERM)  # while the finish is being set up
        return Parts(**kw)

    monkeypatch.setattr(create, "Parts", parts)
    code, _, _ = env.run(human=True)
    assert code == 143
    assert pairs(env)[-1] == ("outcome", "create", "failed")
    assert_clean(env)


def test_the_signals_are_deferred_before_the_parts_of_the_finish_are_built(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(monkeypatch)

    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        raise CliError("lower_failed", "refused", details={})  # no write is opened

    monkeypatch.setattr(create, "write_step", write)
    order: list[str] = []
    defer = CreateCall.defer_signals

    def deferring(self: CreateCall) -> None:
        order.append("defer")
        defer(self)

    monkeypatch.setattr(CreateCall, "defer_signals", deferring)
    parts = Parts

    def building(**kw: Any) -> Parts:
        order.append("parts")
        return parts(**kw)

    monkeypatch.setattr(create, "Parts", building)
    env.run(human=True)
    assert order[:2] == ["defer", "parts"]


def test_an_async_hook_is_cancelled_when_a_signal_is_remembered_during_post_create() -> None:
    call = _call()
    call.sprint_ran = True  # post-create runs, no write may have landed
    call.exit = Outcome(result={})
    cancels: list[bool] = []

    def post(name: str, object_id: str, fields: Any) -> None:
        call._remember(signal.SIGTERM, None)  # pyright: ignore

    before = {s: signal.getsignal(s) for s, _ in SIGNALS}
    try:
        call.finish(Parts(post=post, wait_hooks=cancels.append))
    finally:
        call.restore_signals()
    assert cancels == [True]
    assert {s: signal.getsignal(s) for s, _ in SIGNALS} == before


# --- async hooks are cancelled on a signal or internal-error exit -------------------------------


def spy_wait(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    cancels: list[bool] = []
    finish = hooks.HookRunner._finish  # pyright: ignore

    def spy(self: hooks.HookRunner, *, cancel: bool) -> None:
        cancels.append(cancel)
        finish(self, cancel=cancel)

    monkeypatch.setattr(hooks.HookRunner, "_finish", spy)
    return cancels


def test_a_created_exit_waits_for_the_async_hooks(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_with(monkeypatch, created())
    cancels = spy_wait(monkeypatch)
    assert env.run(human=True)[0] == 0
    assert cancels == [False]


def test_a_returned_error_waits_for_the_async_hooks(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Review, "interactive", lambda self, tty: Cancelled(self.plan()))
    cancels = spy_wait(monkeypatch)
    assert env.run(human=True)[0] == 20
    assert cancels == [False]


def test_an_internal_error_cancels_the_async_hooks(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interactive(self: Review, tty: Tty) -> Approved:
        self.plan()
        raise RuntimeError("bug")

    monkeypatch.setattr(Review, "interactive", interactive)
    cancels = spy_wait(monkeypatch)
    assert env.run(human=True)[0] == 1
    assert cancels == [True]


@pytest.mark.parametrize(("sig", "expected"), SIGNALS)
def test_a_signal_exit_cancels_the_async_hooks(
    env: Env, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, expected: int
) -> None:
    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        signal.raise_signal(sig)
        call.end_write(rec)
        raise AssertionError("unreachable")

    write_with(monkeypatch, write)
    cancels = spy_wait(monkeypatch)
    assert env.run(human=True)[0] == expected
    assert cancels == [True]


def test_a_signal_exit_kills_a_running_async_post_create_hook(
    tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = shlex.join([sys.executable, str(PROBE), str(out), "sleep=30"])
    e = Env(tmp_path, extra_config={"hooks": {"post-create": [{"cmd": cmd, "async": True}]}})
    e.seed()
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)

    def write(call: CreateCall, review: Review, approved: Approved) -> Outcome:
        rec = open_create(call, approved)
        signal.raise_signal(signal.SIGTERM)
        call.end_write(rec)
        raise AssertionError("unreachable")

    write_with(monkeypatch, write)
    started = time.monotonic()
    code, _, _ = e.run(human=True)
    assert code == 143
    assert time.monotonic() - started < 20  # not the 30 seconds of the hook
    [event] = log_events(e, "hook_result")
    assert event["timed_out"] is True and event["async"] is True
    assert_clean(e)


# --- finish: each part and each record stands alone --------------------------------------------


class _Log:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def try_append(self, event: str, *, level: str, **fields: Any) -> bool:
        self.events.append({"event": event, "level": level, **fields})
        return True


class _Audit:
    def __init__(self, fail_first: bool = False) -> None:
        self.entries: list[audit.AuditEntry] = []
        self.fail_first = fail_first

    def append(self, entry: audit.AuditEntry) -> dict[str, Any]:
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError("unexpected")
        self.entries.append(entry)
        return {}


def _unit_call(auditor: Any, logger: Any) -> CreateCall:
    call = CreateCall(actor="human:tester", decision_ids=(), auditor=auditor, logger=logger)
    call.draft_id = D0
    return call


def test_one_unexpected_error_closing_a_record_leaves_the_others_paired() -> None:
    a, lg = _Audit(fail_first=True), _Log()
    call = _unit_call(a, lg)
    call.records = [
        OpenRecord("a" * 22, "create", "main/PROJ", {}, may_have_landed=True),
        OpenRecord("b" * 22, "sprint_add", "main/PROJ", {}),
    ]
    call.finish(Parts())
    assert [e.attempt_id for e in a.entries] == ["b" * 22]  # the second record still closed
    assert [e["code"] for e in lg.events] == ["audit_outcome_failed"]
    assert all(r.closed for r in call.records)


def test_a_failed_part_is_logged_by_name_and_skips_nothing() -> None:
    lg = _Log()
    call = _unit_call(_Audit(), lg)
    ran: list[str] = []

    def boom() -> None:
        raise RuntimeError("provider text")

    def ok(name: str) -> Any:
        return lambda: ran.append(name)

    parts = Parts(
        delete_workdir=boom,
        release_lease=boom,
        wait_hooks=lambda cancel: boom(),
        close_terminal=boom,
        close_store=ok("store"),
    )
    call.finish(parts)
    assert ran == ["store"]
    assert [e["code"] for e in lg.events] == [
        "finish_delete_workdir_failed",
        "finish_release_lease_failed",
        "finish_wait_hooks_failed",
        "finish_close_terminal_failed",
    ]
    assert "provider text" not in json.dumps(lg.events)
    for event in lg.events:
        log.validate_record({"ts": "2026-01-01T00:00:00Z", "seq": 1, **event})


def test_a_signal_noted_by_a_failed_part_is_not_a_failure() -> None:
    lg = _Log()
    call = _unit_call(_Audit(), lg)

    def interrupted() -> None:
        raise SignalExit(143, signal.SIGTERM)

    call.finish(Parts(release_lease=interrupted))
    assert call.pending_signal == signal.SIGTERM and lg.events == []


def test_a_lease_that_cannot_be_held_still_runs_post_create_without_it() -> None:
    lg = _Log()
    call = _unit_call(_Audit(), lg)
    call.sprint_ran = True
    posted: list[str] = []

    def hold() -> Any:
        raise RuntimeError("cannot start the renewal thread")

    call.finish(Parts(post=lambda name, oid, fields: posted.append(name), hold=hold))
    assert posted == ["post-create"]
    assert [e["code"] for e in lg.events] == ["lease_hold_failed"]


def test_the_failure_logs_never_reach_the_result_warning_enum() -> None:
    schema = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())
    text = json.dumps(schema["$defs"]["warning_code"])
    for code in ("finish_", "lease_hold_failed", "audit_outcome_failed"):
        assert code not in text


def test_the_unit_exit_after_a_landed_write_is_unknown_for_an_internal_error() -> None:
    call = _call()
    call.records.append(OpenRecord("id", "create", "main/PROJ", {}, may_have_landed=True))
    call.exit = CliError("internal", "internal error (RuntimeError)")
    final = call.final_exit()
    assert isinstance(final, CliError) and final.code == "outcome_unknown"
    assert call.final_code() == 12


@pytest.mark.parametrize(
    ("facts_", "attempt", "dedupe"),
    [
        (
            ("created", 1, "a" * 64, "ticket-create:" + "c" * 32),
            {"n": 1, "plan_sha256": "a" * 64},
            "ticket-create:" + "c" * 32,
        ),
        (
            ("created", 1, "a" * 64, "ticket-create:" + "c" * 32 + ":2"),
            {"n": 1, "plan_sha256": "a" * 64},
            "ticket-create:" + "c" * 32 + ":2",
        ),
        (("created", 1, "xyz", "ticket-create:" + "c" * 32), None, "ticket-create:" + "c" * 32),
        (("created", 0, "a" * 64, "ticket-create:" + "c" * 32), None, "ticket-create:" + "c" * 32),
        (
            ("created", True, "a" * 64, "ticket-create:" + "c" * 32),
            None,
            "ticket-create:" + "c" * 32,
        ),
        (("created", 1, "a" * 64, "key with\nnewline"), {"n": 1, "plan_sha256": "a" * 64}, None),
        (("created", 1, "A" * 64, "ticket-create:" + "c" * 32 + ":0"), None, None),
    ],
)
def test_attempt_facts_are_validated_against_the_shapes(
    facts_: tuple[Any, ...], attempt: Any, dedupe: Any
) -> None:
    call = _call()
    call.site, call.project, call.draft_id = "main", "PROJ", D0
    call.attempt_made(AttemptFacts(*facts_))
    fields = call.post_create_fields()
    assert fields["attempt"] == attempt and fields["dedupe_key"] == dedupe
    hooks.build_payload("post-create", D0, fields)
