"""``create``'s accept step (issue #38; Create order, step 6a, T15, ``--again``).

The in-process tests stand in for the human's ``accept`` (``Review.interactive`` returns
``AcceptChosen``) and run everything else for real: the gate, the plan round, the re-read of the
existing ticket against the fake ``ticketctl``, the lease, the audit and log files and
``cli.main``'s output. The typed ``accept`` itself is tested on a pseudo-terminal in
``test_create_review``.
"""

from __future__ import annotations

import json
import signal
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from ticket_create import create, drafts, transitions
from ticket_create.create import AcceptChosen, Review
from ticket_create.drafts import insert_attempt, resolve_attempt, update_draft
from ticket_create.finish import CreateCall
from ticket_create.state import open_store
from ticket_create.terminal import Tty

from .create_support import D0, KEY0, SHA, Env, plan_doc, sha
from .support import load_sample
from .test_create_finish import (
    assert_clean,
    audit_records,
    guarded_signals,  # noqa: F401 - autouse
    lease_count,
    log_events,
    pairs,
)
from .test_create_sprint import add_fail, add_ok, add_plan, open_sprint, sprint_calls, sprint_writes
from .test_create_write import pty_tty  # noqa: F401 - fixture
from .test_ticketctl_client import envelope

EXISTING = "PROJ-7"
EXISTING_URL = "https://tracker.example/browse/PROJ-7"
BODY = "Stored body"


def get_doc(key: str = EXISTING, **kw: Any) -> dict[str, Any]:
    ticket = {
        **load_sample("ticketctl", "get-fields")["tickets"][0],
        "key": key,
        "title": "Existing one",
        "type": {"name": "Bug", "subtask": False},
        "url": EXISTING_URL,
        **kw,
    }
    return {"errors": [], "tickets": [ticket]}


def answer_get(env: Env, doc: dict[str, Any] | None = None, *, times: int | None = None) -> None:
    env.scenario.add(
        "ticketctl",
        match=["get", EXISTING],
        stdout_json=get_doc() if doc is None else doc,
        schema="ticketctl/cli/get.json",
        times=times,
    )


def choose_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The human types ``accept`` on the first screen (``--again`` as the call gave it)."""

    def interactive(self: Review, tty: Tty) -> AcceptChosen:
        planned = self.plan()
        self.save_overrides()
        assert planned.screen.state == "already_created"
        return AcceptChosen(planned, self.actor, self.again)

    monkeypatch.setattr(Review, "interactive", interactive)


def seed(
    e: Env, status: str = "ready", specs: Sequence[tuple[int, str]] = (), **changes: Any
) -> None:
    """Seed the draft with attempts ``(generation, outcome)``, then put it in ``generation``."""
    gen = int(changes.pop("generation", 0))
    e.seed(status=status, **changes)
    with open_store(e.env) as store:
        for g, outcome in specs:
            update_draft(store.conn, D0, {"generation": g})
            made = insert_attempt(store.conn, D0, plan_sha256=SHA, body_sha256=sha(BODY))
            if outcome != "unknown":
                assert resolve_attempt(store.conn, D0, made.n, outcome)
        update_draft(store.conn, D0, {"generation": gen})


def seeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str = "ready",
    specs: Sequence[tuple[int, str]] = (),
    **changes: Any,
) -> Env:
    e = Env(tmp_path)
    seed(e, status, specs, **changes)
    gen = int(changes.get("generation", 0))
    key = KEY0 if gen == 0 else f"{KEY0}:{gen}"
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY, key=key), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    return e


PTY: list[Tty] = []


@pytest.fixture(autouse=True)
def _tty(pty_tty: Tty) -> Iterator[None]:  # noqa: F811
    PTY[:] = [pty_tty]
    yield
    PTY.clear()


def go(env: Env, *args: str) -> tuple[int, str, str]:
    return env.run(*args, human=True)


def creates(env: Env) -> list[list[str]]:
    return [a for a in env.calls() if a[:1] == ["create"] and "--yes" in a]


def gets(env: Env) -> list[list[str]]:
    return [a for a in env.calls() if a[:1] == ["get"]]


# --- T15 --------------------------------------------------------------------------------------


def test_accept_records_the_existing_ticket_and_calls_no_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    code, out, _ = go(e)
    assert code == 0
    assert EXISTING in out and EXISTING_URL in out
    row = e.row()
    assert (row.status, row.created_key, row.created_url) == ("created", EXISTING, EXISTING_URL)
    assert row.attempts == ()
    assert creates(e) == []
    assert_clean(e)


def test_accept_reads_the_ticket_again_instead_of_trusting_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    assert go(e)[0] == 0
    # one read for the screen and one by the accept step itself
    assert len(gets(e)) == 2
    assert all(any(x.startswith("--fields") for x in a) for a in gets(e))


def test_accept_resolves_every_unknown_attempt_of_the_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(
        tmp_path,
        monkeypatch,
        status="unknown",
        specs=[(0, "unknown"), (0, "unknown"), (0, "failed")],
    )
    code, _, _ = go(e)
    assert code == 0
    row = e.row()
    assert [(a.n, a.outcome, a.ticket_key) for a in row.attempts] == [
        (1, "reused", EXISTING),
        (2, "reused", EXISTING),
        (3, "failed", None),
    ]
    assert row.status == "created"
    assert creates(e) == []


def test_accept_leaves_the_attempts_of_other_generations_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(
        tmp_path,
        monkeypatch,
        status="unknown",
        generation=1,
        specs=[(0, "unknown"), (1, "unknown")],
    )
    assert go(e)[0] == 0
    assert [(a.generation, a.outcome) for a in e.row().attempts] == [(0, "unknown"), (1, "reused")]


def test_accept_with_a_vanished_match_writes_nothing_and_calls_no_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    seed(e, "unknown", [(0, "unknown")])
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY), times=None)
    # the screen's read finds the ticket; the accept step's read says it is gone
    answer_get(e, times=1)
    e.scenario.add(
        "ticketctl",
        match=["get", EXISTING],
        stdout=json.dumps(envelope("not_found")),
        exit=10,
        times=None,
    )
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, _, _ = go(e)
    assert code == 12
    row = e.row()
    assert (row.status, row.created_key, row.created_url) == ("unknown", None, None)
    assert [a.outcome for a in row.attempts] == ["unknown"]
    assert creates(e) == []
    assert audit_records(e) == []
    assert_clean(e)


def test_accept_with_an_unreadable_ticket_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed()
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY), times=None)
    answer_get(e, times=1)
    e.scenario.add("ticketctl", match=["get", EXISTING], stdout="{", exit=1, times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, _, _ = go(e)
    assert code == 12
    assert e.row().created_key is None and audit_records(e) == []
    assert creates(e) == []


def test_accept_without_a_known_key_is_an_internal_error_that_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)

    def interactive(self: Review, tty: Tty) -> AcceptChosen:
        planned = self.plan()
        keyless = replace(planned, screen=replace(planned.screen, existing_key=None))
        return AcceptChosen(keyless, self.actor, self.again)

    monkeypatch.setattr(Review, "interactive", interactive)
    code, _, _ = go(e)
    assert code == 1
    assert e.row().created_key is None and audit_records(e) == [] and creates(e) == []
    assert_clean(e)


def change_row_after_choice(
    monkeypatch: pytest.MonkeyPatch, e: Env, changes: dict[str, object]
) -> None:
    """Another process changes the row between the human's choice and the accept."""
    real = create.Review.interactive

    def racing(self: Review, tty: Tty) -> Any:
        chosen = real(self, tty)
        with open_store(e.env) as store:
            assert update_draft(store.conn, D0, changes)
        return chosen

    monkeypatch.setattr(Review, "interactive", racing)


@pytest.mark.parametrize(
    "changes",
    [{"generation": 3}, {"site": "other"}, {"project": "OTHER"}],
    ids=["generation", "site", "project"],
)
def test_a_changed_row_between_the_choice_and_the_accept_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]
) -> None:
    e = seeded(tmp_path, monkeypatch)
    change_row_after_choice(monkeypatch, e, changes)
    code, _, _ = go(e)
    assert code == 1
    assert e.row().created_key is None and e.row().status == "ready"
    assert audit_records(e) == [] and creates(e) == []


def test_a_row_that_became_created_without_again_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    change_row_after_choice(
        monkeypatch, e, {"status": "created", "created_key": "PROJ-9", "created_url": None}
    )
    code, _, _ = go(e)
    assert code == 1
    assert e.row().created_key == "PROJ-9" and e.row().generation == 0
    assert audit_records(e) == [] and creates(e) == []


# --- the audit record, the log, the hook ------------------------------------------------------


def test_accept_writes_one_accepted_outcome_record_and_no_attempted_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    assert go(e)[0] == 0
    assert pairs(e) == [("outcome", "create", "accepted")]
    [rec] = audit_records(e)
    assert rec["attempt_id"] is None
    assert rec["target"] == "main/PROJ"
    assert rec["result"] == {"key": EXISTING, "outcome": "accepted"}
    assert rec["inputs"]["draft_id"] == D0 and rec["inputs"]["dedupe_key"] == KEY0
    assert rec["actor"].startswith("human:")


def test_a_failed_audit_write_never_changes_an_accept_that_was_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    from ticket_create import audit

    def refuse(self: audit.AuditWriter, entry: audit.AuditEntry) -> dict[str, Any]:
        raise audit.AuditWriteError("audit.jsonl", "disk full")

    monkeypatch.setattr(audit.AuditWriter, "append", refuse)
    code, out, err = go(e)
    assert code == 0 and EXISTING in out, err
    assert e.row().created_key == EXISTING
    assert [w["code"] for w in log_events(e, "warning")] == ["audit_outcome_failed"]


def test_accept_logs_the_state_change_and_no_lower_create_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    assert go(e)[0] == 0
    states = [(r["from"], r["to"], r["reason"]) for r in log_events(e, "draft_state")]
    assert states == [("unknown", "created", "accepted")]
    assert not [r for r in log_events(e, "lower_call") if r.get("call") == "create"]


def test_post_create_runs_once_with_result_reused_and_no_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts: list[dict[str, Any]] = []
    real = CreateCall.post_create_fields

    def spy(self: CreateCall) -> dict[str, Any]:
        out = real(self)
        facts.append(out)
        return out

    monkeypatch.setattr(CreateCall, "post_create_fields", spy)
    e = seeded(tmp_path, monkeypatch)
    assert go(e)[0] == 0
    [f] = facts
    assert f["result"] == "reused" and f["key"] == EXISTING
    assert f["attempt"] is None and f["dedupe_key"] is None and f["sprint_step"] == "none"


# --- json, text, golden -----------------------------------------------------------------------


def test_accept_json_and_golden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    e = seeded(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    code, out, _ = go(e, "--json")
    assert code == 0 and out.isascii()
    doc = json.loads(out)
    stamp = "2026-01-02T03:04:05.123456Z"
    for a in doc["draft"]["attempts"]:
        a.update(attempt_id="A" * 22, started_at=stamp)
    assert doc["ticket"] == {"key": EXISTING, "url": EXISTING_URL, "reused": True}
    assert doc["attempt"] is None and doc["dry_run"] is False
    assert [a["outcome"] for a in doc["draft"]["attempts"]] == ["reused"]
    golden.assert_golden("cli", "create", "accept-recorded", doc)


def test_hostile_ticket_text_never_reaches_the_output_or_the_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed()
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY), times=None)
    answer_get(e, get_doc(title="x\x1b[2J\nstate: ready", url=EXISTING_URL + "\x1b[2J"))
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, out, err = go(e)
    assert code == 0, err
    assert "\x1b" not in out + err
    assert EXISTING in out and "state: ready" not in out + err
    row = e.row()
    assert row.created_key == EXISTING
    assert "\x1b" not in (row.created_url or "")
    for rec in audit_records(e):
        assert "\x1b" not in json.dumps(rec)


# --- signals ----------------------------------------------------------------------------------


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_in_the_accept_window_never_changes_an_accepted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    e = seeded(tmp_path, monkeypatch)
    real = transitions.apply

    def apply(conn: sqlite3.Connection, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T15":
            signal.raise_signal(signum)  # deferred: remembered, not raised
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", apply)
    code, out, _ = go(e)
    assert code == 0 and EXISTING in out
    assert e.row().created_key == EXISTING
    assert_clean(e)


def test_a_signal_in_the_accept_window_is_raised_when_the_accept_was_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    real = transitions.apply

    def apply(conn: sqlite3.Connection, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T15":
            signal.raise_signal(signal.SIGTERM)
            raise transitions.LostRace("the draft changed")
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", apply)
    code, _, _ = go(e)
    assert code == 143
    assert e.row().created_key is None and audit_records(e) == []
    assert_clean(e)


def test_a_lost_lease_before_the_accept_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    real = transitions.apply

    def apply(conn: sqlite3.Connection, draft_id: str, tid: str, **kw: Any) -> Any:
        if tid == "T15":
            conn.execute("DELETE FROM lease")
            conn.commit()
        return real(conn, draft_id, tid, **kw)

    monkeypatch.setattr(transitions, "apply", apply)
    code, _, _ = go(e)
    assert code == 12
    assert e.row().created_key is None and audit_records(e) == [] and creates(e) == []
    assert lease_count(e) == 0


# --- --again ----------------------------------------------------------------------------------


def test_again_on_a_ready_draft_is_exit_2_invalid_combination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    code, _, err = go(e, "--again")
    assert code == 2 and "--again needs a draft" in err
    assert e.row().generation == 0 and audit_records(e) == []


def test_again_dry_run_prints_the_next_generation_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    before = e.row()
    code, out, _ = e.run("--again", "--dry-run", "--json")
    assert code == 0
    assert json.loads(out)["plan"]["generation"] == 1
    assert json.loads(out)["plan"]["dedupe_key"] == f"{KEY0}:1"
    assert e.row() == before
    assert audit_records(e) == []


def test_a_declined_again_leaves_the_generation_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.seed(
        status="created",
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", step="done"),
    )
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])

    def decline(self: Review, tty: Tty) -> create.Cancelled:
        return create.Cancelled(self.plan())

    monkeypatch.setattr(Review, "interactive", decline)
    before = e.row()
    code, _, _ = go(e, "--again")
    assert code == 20
    row = e.row()
    assert row.generation == 0 == before.generation
    assert (row.created_key, row.created_url, row.sprint) == (
        "PROJ-1",
        "https://x.example/PROJ-1",
        before.sprint,
    )
    assert audit_records(e) == []


def test_again_generation_reset_on_accept_sets_key_url_and_sprint_as_in_t10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    seed(
        e,
        "unknown",
        [(0, "unknown")],
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", step="done"),
    )
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY, key=f"{KEY0}:1"), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, out, _ = go(e, "--again")
    assert code == 0 and EXISTING in out
    row = e.row()
    assert row.generation == 1
    assert (row.created_key, row.created_url) == (EXISTING, EXISTING_URL)
    assert row.sprint == drafts.Sprint()  # reset: no selector, no step
    # the attempts of the generation the row had before --again are the ones resolved
    assert [(a.generation, a.outcome) for a in row.attempts] == [(0, "reused")]
    assert creates(e) == []
    [rec] = audit_records(e)
    assert rec["inputs"]["dedupe_key"] == f"{KEY0}:1"


def test_again_with_an_explicit_sprint_gives_the_new_generation_that_sprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    seed(e, "unknown", [(0, "unknown")])
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY, key=f"{KEY0}:1"), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    code, _, _ = go(e, "--again", "--sprint", "open")
    assert code == 0
    row = e.row()
    assert row.generation == 1 and row.sprint.selector == "open" and row.sprint.step == "done"


@pytest.mark.parametrize("status", ["created", "sprint_failed"])
def test_again_accept_from_a_created_draft_resets_generation_sprint_and_resolves_old_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    e = Env(tmp_path)
    seed(
        e,
        status,
        [(0, "unknown")],
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(
            selector="open", step="failed" if status == "sprint_failed" else "done"
        ),
    )
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY, key=f"{KEY0}:1"), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, out, err = go(e, "--again")
    assert code == 0 and EXISTING in out, err
    row = e.row()
    assert row.generation == 1
    assert (row.created_key, row.created_url) == (EXISTING, EXISTING_URL)
    assert row.status == "created" and row.sprint == drafts.Sprint()
    assert [(a.generation, a.outcome, a.ticket_key) for a in row.attempts] == [
        (0, "reused", EXISTING)
    ]
    assert creates(e) == []


@pytest.mark.parametrize("status", ["created", "sprint_failed"])
def test_accept_without_again_on_a_created_draft_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    e = Env(tmp_path)
    seed(e, status, created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    code, _, _ = go(e)
    assert code != 0
    row = e.row()
    assert (row.generation, row.created_key) == (0, "PROJ-1")
    assert audit_records(e) == [] and creates(e) == []


def test_a_failure_after_the_accept_was_applied_is_still_exit_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("result building failed")

    monkeypatch.setattr(create, "_result_doc", boom)
    code, out, err = go(e, "--json")
    assert code == 0, err
    assert json.loads(out)["ticket"] == {"key": EXISTING, "url": EXISTING_URL, "reused": True}
    row = e.row()
    assert row.created_key == EXISTING and row.status == "created"
    assert [a.outcome for a in row.attempts] == ["reused"]


# --- the sprint step after an accept (issue #39 helper, wired here) ----------------------------


def sprint_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str = "ready", **changes: Any
) -> Env:
    e = seeded(tmp_path, monkeypatch, status, sprint=drafts.Sprint(selector="open"), **changes)
    open_sprint(e)
    return e


def spy_facts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    real = CreateCall.post_create_fields

    def spy(self: CreateCall) -> dict[str, Any]:
        out = real(self)
        facts.append(out)
        return out

    monkeypatch.setattr(CreateCall, "post_create_fields", spy)
    return facts


def test_accept_then_the_sprint_step_adds_the_existing_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = spy_facts(monkeypatch)
    e = sprint_env(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    add_plan(e)
    add_ok(e)
    code, out, err = go(e)
    assert code == 0, err
    assert out == (
        f"{EXISTING}\n{EXISTING_URL}\nan existing ticket was recorded; nothing was created\n"
        "sprint: done\n"
    )
    row = e.row()
    assert (row.status, row.created_key) == ("created", EXISTING)
    assert row.sprint.step == "done" and row.sprint.id == "2"
    [write] = sprint_writes(e)
    assert write[:3] == ["sprint", "add", EXISTING] and "--sprint=2" in write
    assert creates(e) == []
    assert pairs(e) == [
        ("outcome", "create", "accepted"),
        ("attempted", "sprint_add", "attempted"),
        ("outcome", "sprint_add", "done"),
    ]
    [f] = facts
    assert f["result"] == "reused" and f["key"] == EXISTING and f["sprint_step"] == "done"
    assert f["attempt"] is None and f["dedupe_key"] is None
    assert_clean(e)


def test_accept_then_the_sprint_json_carries_reused_and_the_done_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e)
    add_ok(e)
    code, out, _ = go(e, "--json")
    assert code == 0
    doc = json.loads(out)
    assert doc["ticket"] == {"key": EXISTING, "url": EXISTING_URL, "reused": True}
    assert doc["sprint_step"] == "done" and doc["draft"]["status"] == "created"
    assert doc["sprint"]["step"] == "done"


def test_accept_then_an_unchanged_sprint_plan_records_done_with_no_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e, steps=False)
    code, out, _ = go(e)
    assert code == 0 and "sprint: done" in out
    assert sprint_writes(e) == [] and e.row().sprint.step == "done"
    assert e.row().status == "created"


def test_accept_then_a_failed_sprint_is_a_partial_with_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = spy_facts(monkeypatch)
    e = sprint_env(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    add_plan(e)
    add_fail(e, 11, "vetoed", details={"hook": "pre-sprint", "hook_stderr": "no sprints today"})
    code, out, _ = go(e, "--json")
    assert code == 12
    doc = json.loads(out)
    error = doc["error"]
    assert error["code"] == "partial" and error["details"]["key"] == EXISTING
    assert error["details"]["step"] == "sprint_add"
    assert doc["ticket"] == {"key": EXISTING, "url": EXISTING_URL, "reused": True}
    assert doc["sprint_step"] == "failed" and doc["draft"]["status"] == "sprint_failed"
    row = e.row()
    assert row.created_key == EXISTING and row.sprint.step == "failed"
    assert [a.outcome for a in row.attempts] == ["reused"]  # the accept stands
    assert pairs(e) == [
        ("outcome", "create", "accepted"),
        ("attempted", "sprint_add", "attempted"),
        ("outcome", "sprint_add", "failed"),
    ]
    assert creates(e) == []
    [f] = facts
    assert f["result"] == "partial" and f["sprint_step"] == "failed" and f["key"] == EXISTING
    assert_clean(e)


def test_accept_then_a_failed_sprint_words_the_partial_as_recorded_not_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch, status="unknown", specs=[(0, "unknown")])
    add_plan(e)
    add_fail(e, 11, "vetoed", details={"hook": "pre-sprint"})
    code, out, _ = go(e, "--json")
    assert code == 12
    message = json.loads(out)["error"]["message"]
    assert message.startswith(f"the existing ticket {EXISTING} was recorded but adding it")
    assert "created" not in message


def test_accept_then_a_failed_sprint_plan_is_a_partial_with_nothing_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--dry-run"],
        stdout_json=envelope("sprint_closed", reason="sprint_closed"),
        schema="ticketctl/cli/error.json",
        exit=20,
    )
    code, out, _ = go(e, "--json")
    error = json.loads(out)["error"]
    assert code == 12 and error["code"] == "partial" and error["details"]["key"] == EXISTING
    assert error["details"]["step"] == "sprint_dry_run"
    assert sprint_writes(e) == []
    assert e.row().sprint.step == "failed" and e.row().status == "sprint_failed"


def test_accept_then_an_unknown_sprint_outcome_is_a_partial_never_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e, times=None)
    add_fail(e, 12, "timeout", outcome_unknown=True)
    code, _, err = go(e)
    assert code == 12 and EXISTING in err
    assert len(sprint_writes(e)) == 1
    assert pairs(e)[-1] == ("outcome", "sprint_add", "unknown")


def test_accept_without_a_sprint_never_calls_the_sprint_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = seeded(tmp_path, monkeypatch)
    code, out, _ = go(e)
    assert code == 0 and "sprint" not in out
    assert sprint_calls(e) == [] and e.row().sprint == drafts.Sprint()
    assert pairs(e) == [("outcome", "create", "accepted")]


def test_accept_under_again_with_a_sprint_adds_the_ticket_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    seed(e, "unknown", [(0, "unknown")])
    e.plan(plan_doc(steps=False, match=EXISTING, description=BODY, key=f"{KEY0}:1"), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: PTY[0])
    choose_accept(monkeypatch)
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    code, out, err = go(e, "--again", "--sprint", "open")
    assert code == 0 and "sprint: done" in out, err
    row = e.row()
    assert row.generation == 1 and row.status == "created"
    assert row.sprint.selector == "open" and row.sprint.step == "done"
    assert [(a.generation, a.outcome) for a in row.attempts] == [(0, "reused")]
    [write] = sprint_writes(e)
    assert write[2] == EXISTING


def sprint_write_with_signal(monkeypatch: pytest.MonkeyPatch, signum: int) -> None:
    """A signal that arrives while the sprint write call is in flight."""
    from ticket_create import ticketctl_client as tc

    real = tc.Client.sprint_add_write

    def write(self: tc.Client, *a: Any, **kw: Any) -> Any:
        signal.raise_signal(signum)  # deferred: remembered, not raised
        return real(self, *a, **kw)

    monkeypatch.setattr(tc.Client, "sprint_add_write", write)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_in_the_sprint_write_after_an_accept_never_changes_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e)
    add_ok(e)
    sprint_write_with_signal(monkeypatch, signum)
    code, out, _ = go(e)
    assert code == 0 and "sprint: done" in out
    assert e.row().sprint.step == "done"
    assert_clean(e)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_in_a_failed_sprint_write_after_an_accept_is_still_a_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e)
    add_fail(e, 11, "vetoed")
    sprint_write_with_signal(monkeypatch, signum)
    code, out, err = go(e, "--json")
    assert code == 12, err  # partial with the key: never 130, 129 or 143
    assert json.loads(out)["error"]["details"]["key"] == EXISTING
    assert e.row().created_key == EXISTING and e.row().status == "sprint_failed"
    assert_clean(e)


def test_a_failure_building_the_result_after_a_failed_sprint_is_still_the_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = sprint_env(tmp_path, monkeypatch)
    add_plan(e)
    add_fail(e, 11, "vetoed")

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("result building failed")

    monkeypatch.setattr(create, "_result_doc", boom)
    code, _, err = go(e)
    assert code == 12 and EXISTING in err
    assert e.row().status == "sprint_failed"
