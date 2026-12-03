"""``create``'s sprint step and the sprint-only run (issue #39; Sprint step, T16, T17).

The in-process tests stand in for the human (``Review.interactive`` returns ``Approved``; the
sprint screen's answer comes from a patched ``read_answer``) and run everything else for real:
the gate, the resolution of the sprint, the plan round and the writes against the fake
``ticketctl``, the lease, the audit and log files, the ``post-create`` hook and ``cli.main``'s
output. The prompt itself, the death between the create and the sprint step and a signal in the
sprint write run the real command in a child on a pseudo-terminal.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.test_hooks import PROBE
from ticket_create import audit, drafts, sprint
from ticket_create import ticketctl_client as tc
from ticket_create.errors import CliError
from ticket_create.terminal import Tty

from .create_support import D0, KEY0, Env, plan_doc
from .pty_session import PtySession
from .support import load_sample
from .test_create_finish import (
    assert_clean,
    audit_records,
    guarded_signals,  # noqa: F401 - autouse
    hook_payloads,
    lease_count,
    log_events,
    pairs,
)
from .test_create_write import (  # noqa: F401
    answer_fail,
    answer_ok,
    approve,
    start,
    writes,
)
from .test_ticketctl_client import envelope

OK = load_sample("ticketctl", "create-ok")
KEY = OK["key"]
URL = OK["url"]
HASH2 = "2" * 64
PLAN_SCHEMA = "ticketctl/cli/sprint-add.json"
LIST_SCHEMA = "ticketctl/cli/sprints-list.json"
SHOW_SCHEMA = "ticketctl/cli/sprints-show.json"
ERR_SCHEMA = "ticketctl/cli/error.json"
Pty = Callable[..., PtySession]


# --- scripting the fake ticketctl -------------------------------------------------------------


def sprint_row(
    id: int,
    name: str | None = None,
    state: str = "future",
    start: str | None = None,
    board: int = 1,
) -> dict[str, Any]:
    return {
        "id": id,
        "name": name or f"Sprint {id}",
        "state": state,
        "start": start,
        "end": None,
        "board": board,
    }


def listing(e: Env, rows: list[dict[str, Any]], state: str | None = None) -> None:
    match = ["sprints", "list"] + ([f"--state={state}"] if state else [])
    e.scenario.add(
        "ticketctl",
        match=match,
        stdout_json={"site": "main", "sprints": rows},
        schema=LIST_SCHEMA,
        times=None,
    )


def show(e: Env, row: dict[str, Any]) -> None:
    e.scenario.add(
        "ticketctl",
        match=["sprints", "show"],
        stdout_json={"site": "main", "sprint": row},
        schema=SHOW_SCHEMA,
        times=None,
    )


def open_sprint(e: Env, id: int = 2, name: str = "Sprint two") -> None:
    listing(e, [sprint_row(id, name, state="active")], state="active")


def add_plan(
    e: Env,
    *,
    sha: str = HASH2,
    steps: bool = True,
    warnings: tuple[str, ...] = (),
    times: int | None = 1,
    checked: bool = True,
) -> None:
    doc = {
        "action": "sprint_add",
        "site": "main",
        "key": KEY,
        "actor": "human:tester",
        "steps": [{"kind": "sprint_add", "sprint": "2"}] if steps else [],
        "changes": [{"name": "sprints", "from": [], "to": ["2: Sprint two"]}] if steps else [],
        "warnings": list(warnings),
        "dedupe_key": None,
        "dedupe_match": None,
        "plan_sha256": sha,
    }
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--dry-run"],
        stdout_json=doc if checked else None,
        stdout=None if checked else json.dumps(doc),
        schema=PLAN_SCHEMA if checked else None,
        times=times,
    )


def add_ok(e: Env, *, times: int | None = 1, delay: float = 0.0) -> None:
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes"],
        stdout_json=load_sample("ticketctl", "sprint-add-ok"),
        schema=PLAN_SCHEMA,
        delay=delay,
        times=times,
    )


def add_fail(
    e: Env,
    exit: int,
    code: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    message: str = "provider text",
    outcome_unknown: bool = False,
    times: int | None = 1,
) -> None:
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes"],
        stdout_json=envelope(
            code,
            reason=reason,
            details=details,
            message=message,
            outcome_unknown=outcome_unknown,
        ),
        schema=ERR_SCHEMA,
        exit=exit,
        times=times,
    )


def sprint_calls(e: Env) -> list[list[str]]:
    return [a for a in e.calls() if a[:2] == ["sprint", "add"]]


def sprint_writes(e: Env) -> list[list[str]]:
    return [a for a in sprint_calls(e) if "--yes" in a]


def make_env(tmp_path: Path, out: Path | None = None, *, status: str = "ready", **seed: Any) -> Env:
    extra: dict[str, object] = {}
    if out is not None:
        cmd = shlex.join([sys.executable, str(PROBE), str(out)])
        extra["hooks"] = {"post-create": [{"cmd": cmd}]}
    e = Env(tmp_path, extra_config=extra)
    e.seed(status=status, **seed)
    e.plan(times=None)
    return e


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


@pytest.fixture
def env(tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    """A ready draft that asked for the open sprint, the human saying yes to the create plan."""
    e = make_env(tmp_path, out, sprint=drafts.Sprint(selector="open"))
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    return e


def answers(monkeypatch: pytest.MonkeyPatch, *texts: str | None) -> list[str]:
    """The sprint screen's answers, in order; returns the questions asked."""
    asked: list[str] = []
    queue = list(texts)

    def read(tty: Tty, question: str) -> str | None:
        asked.append(question)
        return queue.pop(0) if queue else None

    monkeypatch.setattr(sprint, "read_answer", read)
    return asked


def go(e: Env, *args: str) -> tuple[int, str, str]:
    return e.run(*args, human=True)


def done_env(env: Env) -> Env:
    """A full create that finds the open sprint and adds the ticket to it."""
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_ok(env)
    return env


# --- the full create: resolution -----------------------------------------------------------


def test_open_is_added_after_the_create(env: Env, out: Path) -> None:
    done_env(env)
    code, stdout, _ = go(env)
    assert code == 0 and stdout == f"{KEY}\n{URL}\nsprint: done\n"
    row = env.row()
    assert row.status == "created" and row.created_key == KEY
    assert row.sprint == drafts.Sprint(
        selector="open", id="2", name="Sprint two", board=None, step="done"
    )
    names = [
        " ".join(a[:2]) + (" write" if a[0] == "sprint" and "--yes" in a else "")
        for a in env.calls()
        if a[0] in ("create", "sprint")
    ]
    assert names == [
        "create --dry-run",
        "create --yes",
        "sprint add",
        "sprint add write",
    ]
    plan, write = sprint_calls(env)
    assert "--dry-run" in plan and "--yes" not in plan
    assert write[:3] == ["sprint", "add", KEY] and "--yes" in write
    assert f"--expect-plan={HASH2}" in write and "--sprint=2" in write
    assert "--actor=human:tester" in write and "--site=main" in write
    assert pairs(env) == [
        ("attempted", "create", "attempted"),
        ("attempted", "sprint_add", "attempted"),
        ("outcome", "create", "created"),
        ("outcome", "sprint_add", "done"),
    ]
    sprint_record = [r for r in audit_records(env) if r["action"] == "sprint_add"]
    assert sprint_record[0]["inputs"] == {
        "draft_id": D0,
        "plan_sha256": HASH2,
        "override_escalation": None,
    }
    assert sprint_record[0]["target"] == "main/PROJ"
    [payload] = hook_payloads(out)
    assert payload["result"] == "created" and payload["sprint_step"] == "done"
    assert payload["key"] == KEY
    assert_clean(env)


def test_the_result_document_carries_the_done_step(env: Env) -> None:
    done_env(env)
    code, out, _ = go(env, "--json")
    assert code == 0
    doc = json.loads(out)
    assert doc["sprint_step"] == "done"
    assert doc["sprint"] == {
        "selector": "open",
        "id": "2",
        "name": "Sprint two",
        "board": None,
        "step": "done",
    }
    assert doc["draft"]["status"] == "created"
    golden.assert_golden("cli", "create", "write-created-sprint", _stable(doc))


def _stable(doc: dict[str, Any]) -> dict[str, Any]:
    stamp = "2026-01-02T03:04:05.123456Z"
    doc["draft"]["attempts"] = [
        {**a, "attempt_id": "A" * 22, "started_at": stamp} for a in doc["draft"]["attempts"]
    ]
    doc["attempt"] = {**doc["attempt"], "attempt_id": "A" * 22, "started_at": stamp}
    return doc


def test_open_asks_for_the_active_sprints_and_lists_up_to_500(env: Env) -> None:
    done_env(env)
    assert go(env)[0] == 0
    [listed] = [a for a in env.calls() if a[:2] == ["sprints", "list"]]
    assert "--state=active" in listed and "--limit=500" in listed


def test_the_screen_shows_the_resolved_sprint_before_anything_is_written(env: Env) -> None:
    open_sprint(env)
    code, out, _ = env.run("--dry-run", "--json", "--sprint", "open")
    assert code == 0
    doc = json.loads(out)
    assert doc["sprint"]["id"] == "2" and doc["sprint"]["name"] == "Sprint two"
    assert doc["plan"]["sprint"]["id"] == "2" and doc["sprint_step"] == "none"
    assert env.row().sprint == drafts.Sprint(selector="open")  # saved: the selector only
    assert [a for a in env.calls() if a[0] == "sprint"] == []
    code, text, _ = env.run("--dry-run")
    assert code == 0 and "sprint: id 2" in text


def test_no_active_sprint_is_exit_20_no_sprint_before_anything_is_written(env: Env) -> None:
    listing(env, [], state="active")
    code, out, _ = go(env, "--json")
    assert code == 20
    err = json.loads(out)["error"]
    assert (err["code"], err["reason"]) == ("refused", "no_sprint")
    assert [a for a in env.calls() if a[0] == "create" and "--yes" in a] == []
    assert audit_records(env) == [] and env.row().status == "ready"
    assert_clean(env)


def test_several_active_sprints_are_exit_21_with_the_candidates(env: Env) -> None:
    listing(
        env,
        [sprint_row(2, "Sprint two", "active"), sprint_row(4, "Sprint four", "active")],
        state="active",
    )
    code, out, _ = go(env, "--json")
    assert code == 21
    err = json.loads(out)["error"]
    assert err["code"] == "ambiguous"
    assert err["details"]["candidates"] == ["2: Sprint two", "4: Sprint four"]
    assert audit_records(env) == [] and env.row().status == "ready"


@pytest.mark.parametrize(
    ("rows", "chosen"),
    [
        (
            [
                sprint_row(7, start="2026-03-01T00:00:00Z"),
                sprint_row(9, start="2026-02-01T00:00:00Z"),
            ],
            9,
        ),
        ([sprint_row(9, start="2026-03-01T00:00:00Z"), sprint_row(4)], 9),  # a start beats none
        ([sprint_row(7), sprint_row(3), sprint_row(5)], 3),  # no start at all: the lowest id
        (
            [
                sprint_row(8, start="2026-02-01T08:00:00Z"),
                sprint_row(6, start="2026-02-01T09:00:00Z"),
            ],
            8,
        ),
        (
            [
                sprint_row(5, start="2026-02-01T00:00:00Z"),
                sprint_row(2, start="2026-02-01T00:00:00Z"),
            ],
            2,
        ),
    ],
)
def test_next_is_the_earliest_start_else_the_lowest_id(
    env: Env, rows: list[Any], chosen: int
) -> None:
    listing(env, rows, state="future")
    answer_ok(env)
    add_plan(env)
    add_ok(env)
    code, out, _ = go(env, "--json", "--sprint", "next")
    assert code == 0, out
    assert json.loads(out)["sprint"]["id"] == str(chosen)
    [listed] = [a for a in env.calls() if a[:2] == ["sprints", "list"]]
    assert "--state=future" in listed and "--limit=500" in listed
    assert f"--sprint={chosen}" in sprint_writes(env)[0]


def test_no_future_sprint_is_exit_20_no_sprint(env: Env) -> None:
    listing(env, [], state="future")
    code, out, _ = go(env, "--json", "--sprint", "next")
    assert code == 20 and json.loads(out)["error"]["reason"] == "no_sprint"
    assert audit_records(env) == []


def test_a_list_that_may_be_cut_never_decides_next(env: Env) -> None:
    rows = [sprint_row(i, start=f"2026-02-{(i % 28) + 1:02}T00:00:00Z") for i in range(1, 501)]
    listing(env, rows, state="future")
    code, out, _ = go(env, "--json", "--sprint", "next")
    assert code == 12 and json.loads(out)["error"]["code"] == "lower_failed"
    assert audit_records(env) == [] and env.row().status == "ready"


def test_a_start_that_is_not_a_date_is_a_lower_failure() -> None:
    # the pinned schema keeps this from happening; the resolver still never guesses
    bad = tc.Sprint(id=3, name="x", state="future", start="soon", end=None, board=1)
    with pytest.raises(CliError) as e:
        sprint._start(bad)  # pyright: ignore[reportPrivateUsage]
    assert e.value.code == "lower_failed"


def test_an_id_is_read_with_sprints_show(env: Env) -> None:
    show(env, sprint_row(5, "Sprint five", "future"))
    answer_ok(env)
    add_plan(env)
    add_ok(env)
    code, _, _ = go(env, "--sprint", "5")
    assert code == 0
    [shown] = [a for a in env.calls() if a[:2] == ["sprints", "show"]]
    assert shown[2] == "5"
    assert "--sprint=5" in sprint_writes(env)[0]
    assert env.row().sprint.id == "5" and env.row().sprint.selector == "5"


def test_a_closed_sprint_is_exit_20_sprint_closed(env: Env) -> None:
    show(env, sprint_row(1, "Sprint one", "closed"))
    code, out, _ = go(env, "--json", "--sprint", "1")
    assert code == 20 and json.loads(out)["error"]["reason"] == "sprint_closed"
    assert audit_records(env) == [] and env.row().status == "ready"


def test_a_sprint_that_does_not_exist_is_exit_20_no_sprint(env: Env) -> None:
    env.scenario.add(
        "ticketctl",
        match=["sprints", "show"],
        stdout_json=envelope("not_found"),
        schema=ERR_SCHEMA,
        exit=10,
    )
    code, out, _ = go(env, "--json", "--sprint", "99")
    assert code == 20 and json.loads(out)["error"]["reason"] == "no_sprint"


def test_the_board_is_passed_to_the_list_and_the_sprint_add(env: Env) -> None:
    listing(env, [sprint_row(2, state="active")], state="active")
    answer_ok(env)
    add_plan(env)
    add_ok(env)
    assert go(env, "--board", "Board A")[0] == 0
    [listed] = [a for a in env.calls() if a[:2] == ["sprints", "list"]]
    assert "--board=Board A" in listed
    assert all("--board=Board A" in a for a in sprint_calls(env))
    assert env.row().sprint.board == "Board A"


def test_a_full_create_without_a_sprint_asks_for_none(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_ok(e)
    code, out, _ = go(e)
    assert code == 0 and out == f"{KEY}\n{URL}\n"
    assert [a for a in e.calls() if a[0] in ("sprint", "sprints")] == []
    assert pairs(e) == [("attempted", "create", "attempted"), ("outcome", "create", "created")]
    assert e.row().sprint == drafts.Sprint()


# --- the full create: how the step ends ---------------------------------------------------


def test_a_vetoed_sprint_is_a_partial_with_the_key(env: Env, out: Path) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_fail(env, 11, "vetoed", details={"hook": "pre-sprint", "hook_stderr": "no sprints today"})
    code, stdout, err = go(env, "--json")
    assert code == 12
    doc = json.loads(stdout)
    error = doc["error"]
    assert error["code"] == "partial" and error["details"]["key"] == KEY
    assert error["details"]["step"] == "sprint_add"
    assert error["details"]["hook_stderr"] == "no sprints today"
    assert doc["ticket"] == {"key": KEY, "url": URL, "reused": False}
    assert doc["sprint_step"] == "failed" and doc["draft"]["status"] == "sprint_failed"
    golden.assert_golden("cli", "create", "write-sprint-partial", _stable(doc))
    row = env.row()
    assert row.status == "sprint_failed" and row.created_key == KEY and row.sprint.step == "failed"
    assert row.sprint.id == "2"
    assert pairs(env)[-2:] == [
        ("outcome", "create", "created"),
        ("outcome", "sprint_add", "failed"),
    ]
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"
    assert payload["key"] == KEY
    assert_clean(env)
    assert len(writes(env)) == 1  # the create is never repeated


def test_a_partial_prints_the_key_in_the_text_output(env: Env) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_fail(env, 20, "sprint_closed", reason="sprint_closed")
    code, _, err = go(env)
    assert code == 12 and KEY in err and "sprint_closed" in err


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (12, "rejected", None),
        (12, "unavailable", None),
        (20, "sprint_closed", "sprint_closed"),
        (21, "ambiguous_sprint", None),
        (22, "invalid_request", "invalid_value"),
    ],
)
def test_every_definite_failure_is_a_partial_and_closes_the_pair(
    env: Env, exit: int, code: str, reason: str | None
) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_fail(env, exit, code, reason=reason)
    got, out, _ = go(env, "--json")
    assert got == 12 and json.loads(out)["error"]["code"] == "partial"
    assert [r["result"]["outcome"] for r in audit_records(env) if r["action"] == "sprint_add"] == [
        "attempted",
        "failed",
    ]
    assert env.row().sprint.step == "failed" and env.row().status == "sprint_failed"
    assert len(sprint_writes(env)) == 1
    assert_clean(env)


def test_a_failed_sprint_plan_is_a_partial_with_nothing_sent(env: Env, out: Path) -> None:
    open_sprint(env)
    answer_ok(env)
    env.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--dry-run"],
        stdout_json=envelope("sprint_closed", reason="sprint_closed"),
        schema=ERR_SCHEMA,
        exit=20,
    )
    code, stdout, _ = go(env, "--json")
    error = json.loads(stdout)["error"]
    assert code == 12 and error["code"] == "partial"
    assert error["details"]["step"] == "sprint_dry_run"
    assert sprint_writes(env) == []
    assert [r["action"] for r in audit_records(env)] == ["create", "create"]
    assert env.row().sprint.step == "failed" and env.row().status == "sprint_failed"
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"


def test_an_unknown_sprint_outcome_is_a_partial_that_is_never_repeated(env: Env, out: Path) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env, times=None)
    add_fail(env, 12, "timeout", outcome_unknown=True)
    code, stdout, _ = go(env, "--json")
    assert code == 12
    error = json.loads(stdout)["error"]
    assert error["code"] == "partial" and error["details"]["key"] == KEY
    assert len(sprint_writes(env)) == 1  # one write whose answer is not known: never repeated
    assert pairs(env)[-1] == ("outcome", "sprint_add", "unknown")
    assert env.row().sprint.step == "failed" and env.row().status == "sprint_failed"
    assert hook_payloads(out)[0]["result"] == "partial"
    assert_clean(env)


def test_an_unchanged_plan_records_done_with_no_write(env: Env, out: Path) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env, steps=False)
    code, stdout, _ = go(env)
    assert code == 0 and "sprint: done" in stdout
    assert sprint_writes(env) == []
    assert pairs(env) == [("attempted", "create", "attempted"), ("outcome", "create", "created")]
    assert env.row().sprint.step == "done" and env.row().status == "created"
    [payload] = hook_payloads(out)
    assert payload["result"] == "created" and payload["sprint_step"] == "done"


def test_a_stale_ticket_is_planned_again_once(env: Env) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env, sha=HASH2)
    add_plan(env, sha="3" * 64)
    add_fail(env, 20, "stale_ticket", reason="stale_ticket")
    add_ok(env)
    code, _, _ = go(env)
    assert code == 0
    first, second = sprint_writes(env)
    assert f"--expect-plan={HASH2}" in first and f"--expect-plan={'3' * 64}" in second
    sprint_pairs = [
        (r["phase"], r["result"]["outcome"])
        for r in audit_records(env)
        if r["action"] == "sprint_add"
    ]
    assert sprint_pairs == [
        ("attempted", "attempted"),
        ("attempted", "attempted"),
        ("outcome", "failed"),
        ("outcome", "done"),
    ]
    assert env.row().sprint.step == "done"


def test_a_second_stale_ticket_is_a_partial(env: Env) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env, sha=HASH2)
    add_plan(env, sha="3" * 64)
    add_fail(env, 20, "stale_ticket", reason="stale_ticket", times=None)
    code, out, _ = go(env, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "partial"
    assert (
        len(sprint_writes(env)) == 2
        and len([a for a in sprint_calls(env) if "--dry-run" in a]) == 2
    )


def test_a_stale_replan_that_finds_the_ticket_in_the_sprint_is_done(env: Env) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env, sha=HASH2)
    add_plan(env, steps=False)
    add_fail(env, 20, "stale_ticket", reason="stale_ticket")
    code, _, _ = go(env)
    assert code == 0 and len(sprint_writes(env)) == 1
    assert env.row().sprint.step == "done"


def escalate(env: Env, second: str = "ok") -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_fail(
        env,
        13,
        "escalated",
        details={
            "escalated_hooks": ["pre-sprint"],
            "decision_ids": ["dec-1"],
            "hook_stderr": "sprints need review \x1b[31m",
        },
    )
    if second == "ok":
        env.scenario.add(
            "ticketctl",
            match=["sprint", "add", "--yes", "--override-escalation"],
            stdout_json=load_sample("ticketctl", "sprint-add-ok"),
            schema=PLAN_SCHEMA,
        )
    else:
        env.scenario.add(
            "ticketctl",
            match=["sprint", "add", "--yes", "--override-escalation"],
            stdout_json=envelope("escalated", details={"escalated_hooks": ["pre-sprint"]}),
            schema=ERR_SCHEMA,
            exit=13,
        )


def test_an_escalation_asks_the_override_question_and_yes_adds(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    escalate(env)
    asked = answers(monkeypatch, "y")
    code, _, _ = go(env, "--decision-id", "own-1")
    assert code == 0
    assert asked == ["A hook asked for review. Override and create? [y/N] "]
    first, second = sprint_writes(env)
    assert "--override-escalation=ticketctl" not in first
    assert "--override-escalation=ticketctl" in second
    # ticketctl is given the ids it returned; the call's own ids go to the audit
    assert "--decision-id=dec-1" in second and "--decision-id=own-1" not in second
    attempted = [
        r for r in audit_records(env) if r["phase"] == "attempted" and r["action"] == "sprint_add"
    ]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None, "ticketctl"]
    assert attempted[1]["decision_id"] == ["own-1", "dec-1"]
    assert env.row().sprint.step == "done"


@pytest.mark.parametrize("typed", ["n", "", "accept", "x", None])
def test_an_escalation_not_overridden_is_a_partial(
    env: Env, monkeypatch: pytest.MonkeyPatch, typed: str | None
) -> None:
    escalate(env)
    answers(monkeypatch, typed)
    code, out, _ = go(env, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "partial"
    assert len(sprint_writes(env)) == 1
    assert env.row().sprint.step == "failed" and env.row().status == "sprint_failed"


def test_an_escalation_is_overridden_once(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    escalate(env, second="escalated")
    asked = answers(monkeypatch, "y", "y")
    code, _, _ = go(env)
    assert code == 12 and len(asked) == 1 and len(sprint_writes(env)) == 2
    assert env.row().sprint.step == "failed"


def test_the_sprint_step_keeps_the_landed_ticket_when_the_step_blows_up(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    done_env(env)

    def boom(*args: Any, **kw: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(sprint, "after_create", boom)
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert error["code"] == "partial" and error["details"]["key"] == KEY
    assert "boom" not in out
    assert_clean(env)


def test_a_lost_record_of_the_step_still_reports_the_sprint_and_the_key(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    done_env(env)
    monkeypatch.setattr(sprint, "_record", lambda *a, **k: False)
    code, out, _ = go(env, "--json")
    assert code == 12
    error = json.loads(out)["error"]
    assert error["code"] == "partial" and error["details"]["key"] == KEY
    assert pairs(env)[-1] == ("outcome", "sprint_add", "done")


# --- provider text is hostile --------------------------------------------------------------


def test_the_sprint_name_and_the_hook_reason_never_reach_the_audit_or_the_log(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = "Sprint\x1b]0;pwned!\x07 ‮ rtl probe!"
    listing(env, [sprint_row(2, hostile, "active")], state="active")
    answer_ok(env)
    add_plan(env, warnings=("sprint_moved",))
    add_fail(
        env,
        11,
        "vetoed",
        message="hook said \x1b[31m pwned!",
        details={"hook": "pre-sprint", "hook_stderr": "pwned! stderr"},
    )
    code, out, err = go(env, "--json")
    assert code == 12
    assert "\x1b" not in out + err and "‮" not in out + err
    state = env.state_home / "ticket-create"
    for name in ("audit.jsonl", "log.jsonl"):
        raw = (state / name).read_bytes()
        # the probes hold "!" and a space, which no random id, hash or base64url value can contain
        assert b"pwned!" not in raw and b"\x1b" not in raw and b"rtl probe!" not in raw, name


def test_the_hostile_sprint_name_is_stored_sanitized(env: Env) -> None:
    listing(env, [sprint_row(2, "ev\x1b[2Jil", "active")], state="active")
    answer_ok(env)
    add_plan(env)
    add_ok(env)
    assert go(env)[0] == 0
    assert "\x1b" not in (env.row().sprint.name or "")


# --- the sprint-only run -------------------------------------------------------------------


def sprint_only_env(
    tmp_path: Path,
    out: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: str = "created",
    sprint_state: drafts.Sprint | None = None,
) -> Env:
    e = make_env(
        tmp_path,
        out,
        status=status,
        created_key=KEY,
        created_url=URL,
        sprint=sprint_state or drafts.Sprint(),
    )
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    return e


@pytest.fixture
def only_env(tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    """A created draft with no sprint: ``create --sprint open`` is the sprint-only run."""
    return sprint_only_env(tmp_path, out, pty_tty, monkeypatch)


@pytest.fixture
def failed_env(tmp_path: Path, out: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    """A ``sprint_failed`` draft that asked for the open sprint on board B."""
    return sprint_only_env(
        tmp_path,
        out,
        pty_tty,
        monkeypatch,
        status="sprint_failed",
        sprint_state=drafts.Sprint(selector="open", board="B", step="failed"),
    )


def test_a_sprint_only_run_asks_and_adds(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    asked = answers(monkeypatch, "y")
    code, stdout, _ = go(e, "--sprint", "open")
    assert code == 0 and stdout == f"{KEY}\n{URL}\nsprint: done\n"
    assert asked == [f"Add {KEY} to sprint? [y/N] "]
    assert [a for a in e.calls() if a[0] == "create"] == []  # no create call of any kind
    row = e.row()
    assert row.status == "created" and row.attempts == ()
    assert row.sprint == drafts.Sprint(
        selector="open", id="2", name="Sprint two", board=None, step="done"
    )
    assert pairs(e) == [("attempted", "sprint_add", "attempted"), ("outcome", "sprint_add", "done")]
    [payload] = hook_payloads(out)
    golden.validator("hooks/post-create.json").validate(payload)
    assert payload["result"] == "created" and payload["sprint_step"] == "done"
    assert payload["attempt"] is None and payload["dedupe_key"] is None and payload["key"] == KEY
    assert_clean(e)


def test_the_sprint_only_json_document(only_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "yes")
    code, out, _ = go(e, "--sprint", "open", "--json")
    assert code == 0
    doc = json.loads(out)
    assert doc["attempt"] is None and doc["plan"] is None and doc["dry_run"] is False
    assert doc["ticket"] == {"key": KEY, "url": URL, "reused": False}
    assert doc["sprint_step"] == "done" and doc["sprint"]["id"] == "2"
    golden.assert_golden("cli", "create", "sprint-only-done", doc)


def test_the_stored_sprint_is_used_on_a_sprint_failed_draft(
    failed_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_env
    listing(e, [sprint_row(6, state="active")], state="active")
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")
    code, _, _ = go(e)
    assert code == 0
    [listed] = [a for a in e.calls() if a[:2] == ["sprints", "list"]]
    assert "--board=B" in listed  # the stored board
    assert all("--board=B" in a for a in sprint_calls(e))
    assert e.row().status == "created" and e.row().sprint.step == "done"
    assert e.row().sprint.id == "6"


def test_a_sprint_given_on_a_sprint_failed_draft_replaces_the_stored_one(
    failed_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_env
    show(e, sprint_row(8, "Sprint eight", "future"))
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")
    code, _, _ = go(e, "--sprint", "8", "--board", "C")
    assert code == 0
    row = e.row()
    assert (row.sprint.selector, row.sprint.id, row.sprint.board) == ("8", "8", "C")
    assert "--board=C" in sprint_writes(e)[0]


@pytest.mark.parametrize("typed", ["n", "", "Y y", "accept", "yy", None])
def test_declining_exits_20_declined_and_changes_nothing(
    failed_env: Env, monkeypatch: pytest.MonkeyPatch, typed: str | None
) -> None:
    e = failed_env
    before = e.row()
    open_sprint(e)
    add_plan(e)
    answers(monkeypatch, typed)
    code, out, _ = go(e, "--json")
    assert code == 20
    error = json.loads(out)["error"]
    assert (error["code"], error["reason"]) == ("refused", "declined")
    assert e.row() == before and e.row().status == "sprint_failed"
    assert sprint_writes(e) == [] and audit_records(e) == []
    assert_clean(e)


def test_a_declined_run_runs_no_post_create(
    failed_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_env
    open_sprint(e)
    add_plan(e)
    answers(monkeypatch, "n")
    assert go(e)[0] == 20
    assert hook_payloads(out) == []


@pytest.mark.parametrize(
    "flags",
    [
        ("--type", "Bug"),
        ("--parent", "PROJ-1"),
        ("--assign", "me"),
        ("--ticket-label", "x"),
        ("--set", "Note=x"),
        ("--project", "OTHER"),
        ("--site", "alt"),
    ],
)
def test_an_extra_flag_on_a_sprint_only_run_is_invalid_combination(
    only_env: Env, flags: tuple[str, ...]
) -> None:
    e = only_env
    code, out, _ = go(e, "--sprint", "open", *flags, "--json")
    assert code == 2
    error = json.loads(out)["error"]
    assert (error["code"], error["reason"]) == ("usage", "invalid_combination")
    assert e.calls() == [] and audit_records(e) == []
    assert e.row().status == "created" and e.row().sprint == drafts.Sprint()
    assert_clean(e)


def test_the_stored_project_and_site_are_allowed(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")
    assert go(e, "--sprint", "open", "--project", "PROJ", "--site", "main")[0] == 0


def test_a_created_draft_with_no_sprint_and_no_flag_is_already_created(only_env: Env) -> None:
    code, out, _ = go(only_env, "--board", "B", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == "already_created"


def test_a_sprint_only_run_on_a_closed_sprint_is_exit_20_sprint_closed(only_env: Env) -> None:
    show(only_env, sprint_row(1, "Sprint one", "closed"))
    code, out, _ = go(only_env, "--sprint", "1", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == "sprint_closed"
    assert only_env.row().status == "created" and audit_records(only_env) == []
    assert_clean(only_env)


def test_a_sprint_only_run_with_no_sprint_is_exit_20_no_sprint(only_env: Env) -> None:
    listing(only_env, [], state="active")
    code, out, _ = go(only_env, "--sprint", "open", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == "no_sprint"
    assert audit_records(only_env) == []


def test_an_ambiguous_open_sprint_is_exit_21(only_env: Env) -> None:
    listing(
        only_env, [sprint_row(2, state="active"), sprint_row(3, state="active")], state="active"
    )
    code, _, _ = go(only_env, "--sprint", "open")
    assert code == 21


def test_an_empty_plan_records_done_with_no_prompt(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e, steps=False)
    asked = answers(monkeypatch)
    code, stdout, _ = go(e, "--sprint", "open")
    assert code == 0 and asked == [] and "already in the sprint" in stdout
    assert sprint_writes(e) == [] and audit_records(e) == []
    assert e.row().sprint.step == "done" and e.row().status == "created"
    [payload] = hook_payloads(out)
    assert payload["result"] == "created" and payload["sprint_step"] == "done"


def test_a_failed_sprint_only_write_passes_the_exit_through_and_records_failed(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    add_fail(e, 11, "vetoed", details={"hook": "pre-sprint", "hook_stderr": "closed for lunch"})
    answers(monkeypatch, "y")
    code, stdout, _ = go(e, "--sprint", "open", "--json")
    assert code == 11
    assert json.loads(stdout)["error"]["code"] == "vetoed"
    row = e.row()
    assert row.status == "sprint_failed" and row.sprint.step == "failed"
    assert row.sprint.selector == "open" and row.created_key == KEY
    assert pairs(e) == [
        ("attempted", "sprint_add", "attempted"),
        ("outcome", "sprint_add", "failed"),
    ]
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"
    assert_clean(e)


def test_a_retry_after_a_failed_sprint_only_run_goes_to_created(
    failed_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_env
    open_sprint(e)
    add_plan(e, times=None)
    add_fail(e, 12, "unavailable")
    answers(monkeypatch, "y", "y")
    assert go(e)[0] == 12
    assert e.row().status == "sprint_failed"
    add_ok(e)
    master, slave = os.openpty()  # the first run closed its terminal
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: Tty(slave))
    try:
        code, out, err = go(e)
    finally:
        os.close(master)
    assert code == 0, err
    assert e.row().status == "created" and e.row().sprint.step == "done"


def test_an_unknown_sprint_only_outcome_is_exit_12_outcome_unknown(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e, times=None)
    add_fail(e, 12, "timeout", outcome_unknown=True)
    answers(monkeypatch, "y")
    code, out, _ = go(e, "--sprint", "open", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "outcome_unknown"
    assert len(sprint_writes(e)) == 1
    assert pairs(e)[-1] == ("outcome", "sprint_add", "unknown")
    assert e.row().sprint.step == "failed"


def test_a_sprint_only_escalation_is_asked_and_overridden(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    escalate_only(e)
    asked = answers(monkeypatch, "y", "y")
    code, _, _ = go(e, "--sprint", "open")
    assert code == 0
    assert asked == [
        f"Add {KEY} to sprint? [y/N] ",
        "A hook asked for review. Override and create? [y/N] ",
    ]
    assert len(sprint_writes(e)) == 2


def test_a_sprint_only_escalation_declined_exits_13(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    escalate_only(e)
    answers(monkeypatch, "y", "n")
    code, out, _ = go(e, "--sprint", "open", "--json")
    assert code == 13 and json.loads(out)["error"]["code"] == "escalated"
    assert len(sprint_writes(e)) == 1 and e.row().sprint.step == "failed"


def escalate_only(e: Env) -> None:
    open_sprint(e)
    add_plan(e)
    add_fail(
        e, 13, "escalated", details={"escalated_hooks": ["pre-sprint"], "decision_ids": ["d-1"]}
    )
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes", "--override-escalation"],
        stdout_json=load_sample("ticketctl", "sprint-add-ok"),
        schema=PLAN_SCHEMA,
    )


def test_a_sprint_only_dry_run_takes_no_lease_and_writes_nothing(failed_env: Env) -> None:
    e = failed_env
    open_sprint(e)
    add_plan(e, warnings=("sprint_moved",), times=None)
    before = e.row()
    code, out, _ = e.run("--dry-run")
    assert code == 0
    assert "state: sprint_only" in out and f"ticket: {KEY}" in out and "sprint: id 2" in out
    assert f"plan: {HASH2}" in out and "warning: sprint_moved" in out
    assert e.row() == before and sprint_writes(e) == [] and audit_records(e) == []
    assert lease_count(e) == 0 and hook_payloads(e.tmp / "probe") == []
    code, out, _ = e.run("--dry-run", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["dry_run"] is True and doc["plan"] is None
    assert doc["warnings"] == [{"code": "sprint_moved"}]


def test_a_sprint_only_dry_run_with_an_extra_flag_is_invalid_combination(failed_env: Env) -> None:
    code, out, _ = failed_env.run("--dry-run", "--type", "Bug", "--json")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_combination"


def test_the_sprint_only_run_of_a_draft_without_the_key_cannot_happen(only_env: Env) -> None:
    """A ``created`` draft always holds its key; the gate cell for it is the sprint-only run."""
    assert only_env.row().created_key == KEY


def test_no_hook_runs_for_a_sprint_only_error_before_the_write(only_env: Env, out: Path) -> None:
    listing(only_env, [], state="active")
    assert go(only_env, "--sprint", "open")[0] == 20
    assert hook_payloads(out) == []


# --- --again --------------------------------------------------------------------------------


def test_again_with_a_sprint_resolves_it_for_the_new_generation(
    tmp_path: Path,
    out: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = Env(tmp_path)
    e.seed(
        status="created",
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", id="2", name="Sprint two", step="done"),
    )
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    show(e, sprint_row(5, "Sprint five", "future"))
    answer_ok(e)
    add_plan(e)
    add_ok(e)
    code, _, _ = go(e, "--again", "--sprint", "5")
    assert code == 0
    [shown] = [a for a in e.calls() if a[:2] == ["sprints", "show"]]
    assert shown[2] == "5"  # S itself, not the old generation's open sprint
    assert [a for a in e.calls() if a[:2] == ["sprints", "list"]] == []
    assert "--sprint=5" in sprint_writes(e)[0]
    row = e.row()
    assert row.generation == 1 and row.status == "created"
    assert (row.sprint.selector, row.sprint.id, row.sprint.step) == ("5", "5", "done")


def test_again_with_the_stored_selector_still_asks_for_the_sprint(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--sprint open`` equals the stored selector, so it is no override; ``--again`` resets the
    sprint to what the call gave, which is that selector."""
    e = Env(tmp_path)
    e.seed(
        status="created",
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", id="2", name="Sprint two", step="done"),
    )
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    open_sprint(e, 9, "Sprint nine")
    answer_ok(e)
    add_plan(e)
    add_ok(e)
    code, _, _ = go(e, "--again", "--sprint", "open")
    assert code == 0
    assert "--sprint=9" in sprint_writes(e)[0]
    row = e.row()
    assert (row.generation, row.sprint.id, row.sprint.step) == (1, "9", "done")


def test_again_without_a_sprint_does_not_carry_the_old_sprint_over(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = Env(tmp_path)
    e.seed(
        status="created",
        created_key="PROJ-1",
        created_url="https://x.example/PROJ-1",
        sprint=drafts.Sprint(selector="open", id="2", name="Sprint two", step="done"),
    )
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    answer_ok(e)
    code, _, _ = go(e, "--again")
    assert code == 0
    assert [a for a in e.calls() if a[0] in ("sprint", "sprints")] == []
    assert e.row().sprint == drafts.Sprint()


# --- the audit record before the call -----------------------------------------------------


def refuse_sprint_records(monkeypatch: pytest.MonkeyPatch) -> None:
    real = audit.AuditWriter.append

    def append(self: audit.AuditWriter, entry: audit.AuditEntry) -> dict[str, Any]:
        if entry.action == "sprint_add":
            raise audit.AuditWriteError("audit.jsonl", "disk full")
        return real(self, entry)

    monkeypatch.setattr(audit.AuditWriter, "append", append)


def test_a_sprint_audit_record_that_cannot_be_written_sends_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    done_env(env)
    refuse_sprint_records(monkeypatch)
    code, out, _ = go(env, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "partial"
    assert sprint_writes(env) == []  # no record, so no call
    assert pairs(env) == [("attempted", "create", "attempted"), ("outcome", "create", "created")]
    assert env.row().created_key == KEY and env.row().status == "sprint_failed"
    assert_clean(env)


def test_a_sprint_only_audit_failure_is_exit_1_and_changes_nothing(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    refuse_sprint_records(monkeypatch)
    answers(monkeypatch, "y")
    code, stdout, _ = go(e, "--sprint", "open", "--json")
    assert code == 1 and json.loads(stdout)["error"]["code"] == "internal"
    assert sprint_writes(e) == [] and e.row().status == "created"
    assert e.row().sprint == drafts.Sprint()
    assert hook_payloads(out) == []
    assert_clean(e)


def test_a_signal_during_a_definitely_failed_sprint_only_write_ends_the_call(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    """Nothing landed, so the remembered signal is the exit (the write window ends)."""
    e = make_env(
        tmp_path,
        out,
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    open_sprint(e)
    add_plan(e)
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes"],
        stdout_json=envelope("vetoed"),
        schema=ERR_SCHEMA,
        exit=11,
        delay=1.5,
    )
    s = start(pty, e)
    s.wait_for(f"Add {KEY} to sprint? [y/N]")
    s.line("y")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not sprint_writes(e):
        time.sleep(0.05)
    s.send_signal(signal.SIGTERM)
    assert s.wait_exit() == 143
    assert e.row().sprint.step == "failed" and lease_count(e) == 0
    assert pairs(e)[-1] == ("outcome", "sprint_add", "failed")


# --- processes -----------------------------------------------------------------------------

KILL_AT_THE_SPRINT_STEP = """
import os, sys, time
from ticket_create import sprint
from ticket_create.cli import main

marker = sys.argv[1]


def stop(*args, **kwargs):
    with open(marker, "w") as fh:
        fh.write(str(os.getpid()))
    time.sleep(30)  # bounded: the test ends this process long before


sprint.after_create = stop
raise SystemExit(main(sys.argv[2:]))
"""


def wait_for_file(path: Path, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} did not appear")


def test_a_kill_between_the_create_and_the_sprint_step_leaves_sprint_failed(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = make_env(tmp_path, out, sprint=drafts.Sprint(selector="open"))
    open_sprint(e)
    answer_ok(e)
    launcher, marker = tmp_path / "launcher.py", tmp_path / "step.marker"
    launcher.write_text(KILL_AT_THE_SPRINT_STEP)
    argv = [sys.executable, str(launcher), str(marker), *e.argv()]
    s = pty(argv, rows=24, cols=80, env=e.env, timeout=30.0)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    wait_for_file(marker)
    assert marker.read_text() == str(s.pid)  # stopped in the process this test started
    s.send_signal(signal.SIGKILL)
    s.wait_exit()
    row = e.row()
    assert row.created_key == KEY and row.sprint.step == "pending"
    assert row.status == "sprint_failed"  # rest_status reads pending as sprint_failed
    assert [a for a in e.calls() if a[0] == "sprint"] == []
    # `create DRAFT_ID` then runs the sprint-only step with the stored sprint
    add_plan(e)
    add_ok(e)
    s2 = start(pty, e)
    s2.wait_for(f"Add {KEY} to sprint? [y/N]")
    s2.line("y")
    assert s2.wait_exit() == 0
    assert e.row().status == "created" and e.row().sprint.step == "done"
    assert len(writes(e)) == 1  # the ticket was never created twice


def test_the_sprint_only_prompt_on_a_terminal_and_the_screen(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = make_env(
        tmp_path,
        out,
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", board="Board A", step="failed"),
    )
    listing(e, [sprint_row(2, "Sprint \x1b[31mtwo", "active")], state="active")
    add_plan(e, warnings=("sprint_moved",))
    add_ok(e)
    s = start(pty, e)
    s.wait_for(f"Add {KEY} to sprint? [y/N]")
    screen = s.screen
    assert URL in screen and "sprint_moved" in screen and "Board A" in screen
    assert f"ticket: {KEY}" in screen and "sprint: id 2" in screen and f"plan: {HASH2}" in screen
    assert "\x1b" not in screen
    s.line("y")
    assert s.wait_exit() == 0
    assert len(sprint_writes(e)) == 1


def test_a_resize_drops_the_answer_and_draws_again(pty: Pty, tmp_path: Path, out: Path) -> None:
    e = make_env(
        tmp_path,
        out,
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    s = start(pty, e)
    s.wait_for(f"Add {KEY} to sprint? [y/N]")
    s.resize(24, 100)
    s.line("y")  # typed for the old size
    time.sleep(0.5)
    assert sprint_writes(e) == []
    s.wait_for(f"Add {KEY} to sprint? [y/N]")
    s.line("y")
    assert s.wait_exit() == 0
    assert len(sprint_writes(e)) == 1


def test_y_is_refused_when_the_screen_cuts_an_item(pty: Pty, tmp_path: Path, out: Path) -> None:
    e = make_env(
        tmp_path,
        out,
        status="sprint_failed",
        created_key=KEY,
        created_url=URL,
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    listing(e, [sprint_row(2, "A very long sprint name " * 10, "active")], state="active")
    add_plan(e)
    add_ok(e)
    s = start(pty, e, rows=10)
    s.wait_for(f"Add {KEY} to sprint? [y/N]")
    s.line("y")
    assert s.wait_exit() == 20
    assert sprint_writes(e) == [] and e.row().status == "sprint_failed"


def test_a_signal_in_the_sprint_write_never_changes_a_landed_ticket(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = make_env(tmp_path, out, sprint=drafts.Sprint(selector="open"))
    open_sprint(e)
    answer_ok(e)
    add_plan(e)
    add_ok(e, delay=1.5)
    s = start(pty, e)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not sprint_writes(e):
        time.sleep(0.05)
    assert sprint_writes(e)  # the write is in flight (the fake sleeps before it answers)
    s.send_signal(signal.SIGTERM)  # the program's own process group, not the fake's
    assert s.wait_exit() == 0  # the write's own result, never 143
    row = e.row()
    assert row.status == "created" and row.sprint.step == "done"
    assert pairs(e)[-1] == ("outcome", "sprint_add", "done")
    assert [p["result"] for p in hook_payloads(out)] == ["created"]
    assert lease_count(e) == 0


def test_a_signal_during_a_failed_sprint_write_still_reports_the_key(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = make_env(tmp_path, out, sprint=drafts.Sprint(selector="open"))
    open_sprint(e)
    answer_ok(e)
    add_plan(e)
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes"],
        stdout_json=envelope("vetoed"),
        schema=ERR_SCHEMA,
        exit=11,
        delay=1.5,
    )
    s = start(pty, e)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not sprint_writes(e):
        time.sleep(0.05)
    s.send_signal(signal.SIGINT)
    assert s.wait_exit() == 12  # partial with the key: not 130
    assert e.row().created_key == KEY and e.row().status == "sprint_failed"
    assert [p["result"] for p in hook_payloads(out)] == ["partial"]


# --- review round 1 ---------------------------------------------------------------------


def test_a_vetoed_sprint_only_write_validates_against_the_create_schema(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e)
    add_fail(e, 11, "vetoed", details={"hook": "pre-sprint", "hook_stderr": "closed"})
    answers(monkeypatch, "y")
    code, stdout, _ = go(e, "--sprint", "open", "--json")
    doc = json.loads(stdout)
    assert code == 11
    assert list(golden.validator("cli/create.json").iter_errors(doc)) == []
    assert "hook" not in doc["error"]["details"]  # ticketctl's own hook name is not ours
    assert doc["error"]["details"]["hook_stderr"] == "closed"


def test_an_escalated_sprint_step_keeps_ticketctls_hook_name_out_of_the_details(
    only_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    escalate_only(e)
    answers(monkeypatch, "y", "n")
    code, stdout, _ = go(e, "--sprint", "open", "--json")
    doc = json.loads(stdout)
    assert code == 13
    assert list(golden.validator("cli/create.json").iter_errors(doc)) == []
    assert "hook" not in (doc["error"].get("details") or {})


def test_the_escalated_verdict_filters_the_hook_name_through_the_own_hooks() -> None:
    reply = tc._Reply(
        status="error",
        exit=13,
        err=tc._Err(
            code="escalated",
            reason=None,
            message="",
            details={"escalated_hooks": ["pre-sprint"]},
        ),
    )
    verdict = tc._verdict(reply, action="sprint")
    assert verdict.error is not None
    assert not (verdict.error.details or {}).get("hook")


def test_restoring_the_handlers_goes_on_when_the_first_restore_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored: list[int] = []

    def fake(sig: int, old: Any) -> None:
        if not restored:
            restored.append(sig)
            raise KeyboardInterrupt
        restored.append(sig)

    monkeypatch.setattr(sprint, "signal", type("S", (), {"signal": staticmethod(fake)}))
    with pytest.raises(KeyboardInterrupt):
        sprint._restore([(15, "a"), (1, "b")])
    assert restored == [15, 1]


def test_a_vetoed_create_validates_against_the_create_schema(env: Env) -> None:
    open_sprint(env)
    answer_fail(
        env, 11, "vetoed", details={"hook": "pre-create", "hook_stderr": "no creates today"}
    )
    code, stdout, _ = go(env, "--json")
    doc = json.loads(stdout)
    assert code == 11
    assert list(golden.validator("cli/create.json").iter_errors(doc)) == []
    assert "hook" not in doc["error"]["details"]
    assert doc["error"]["details"]["hook_stderr"] == "no creates today"


def test_a_signal_at_the_sprint_only_override_question_records_failed(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.terminal import SignalExit

    e = only_env
    escalate_only(e)
    asked: list[str] = []

    def read(tty: Tty, question: str) -> str | None:
        asked.append(question)
        if len(asked) == 1:
            return "y"
        raise SignalExit(130, signal.SIGINT)

    monkeypatch.setattr(sprint, "read_answer", read)
    code, _, _ = go(e, "--sprint", "open", "--json")
    assert code == 130 and len(asked) == 2
    row = e.row()
    assert row.status == "sprint_failed" and row.sprint.step == "failed"
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"


def test_a_sigterm_at_the_override_question_declines_it(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = make_env(tmp_path, out, sprint=drafts.Sprint(selector="open"))
    escalate(e)
    s = start(pty, e)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    s.wait_for("Override and create? [y/N]")
    s.send_signal(signal.SIGTERM)  # never answered: the wait must end by itself (bounded)
    assert s.wait_exit(15.0) == 12  # the landed ticket's partial, not 143
    assert len(sprint_writes(e)) == 1
    assert e.row().created_key == KEY and e.row().sprint.step == "failed"
    assert [p["result"] for p in hook_payloads(out)] == ["partial"]
    assert lease_count(e) == 0


def test_a_warning_cannot_forge_lines_in_the_sprint_only_dry_run(failed_env: Env) -> None:
    e = failed_env
    open_sprint(e)
    forged = "odd\nticket: FAKE-1\nplan: " + "f" * 64  # the schema forbids it: hostile text
    add_plan(e, warnings=(forged,), times=None, checked=False)
    code, out, _ = e.run("--dry-run")
    assert code == 0
    lines = out.splitlines()
    assert [ln for ln in lines if ln.startswith("ticket:")] == [f"ticket: {KEY}"]
    assert [ln for ln in lines if ln.startswith("plan:")] == [f"plan: {HASH2}"]
    [warning] = [ln for ln in lines if ln.startswith("warning:")]  # one line: nothing forged
    assert warning.startswith("warning: odd ticket: FAKE-1 plan: ff")


def refuse_nth_sprint_record(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    real = audit.AuditWriter.append
    seen: list[int] = []

    def append(self: audit.AuditWriter, entry: audit.AuditEntry) -> dict[str, Any]:
        if entry.action == "sprint_add" and entry.phase == "attempted":
            seen.append(1)
            if len(seen) == n:
                raise audit.AuditWriteError("audit.jsonl", "disk full")
        return real(self, entry)

    monkeypatch.setattr(audit.AuditWriter, "append", append)


def test_an_audit_failure_on_the_second_write_records_failed(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e, sha=HASH2)
    add_plan(e, sha="3" * 64)
    add_fail(e, 20, "stale_ticket", reason="stale_ticket")
    refuse_nth_sprint_record(monkeypatch, 2)
    answers(monkeypatch, "y")
    code, _, _ = go(e, "--sprint", "open", "--json")
    assert code == 1
    assert len(sprint_writes(e)) == 1
    row = e.row()
    assert row.status == "sprint_failed" and row.sprint.step == "failed"
    [payload] = hook_payloads(out)
    assert payload["result"] == "partial" and payload["sprint_step"] == "failed"


def test_a_stale_ticket_after_an_override_is_not_written_again(
    only_env: Env, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = only_env
    open_sprint(e)
    add_plan(e, sha=HASH2)
    add_plan(e, sha="3" * 64)
    add_fail(
        e, 13, "escalated", details={"escalated_hooks": ["pre-sprint"], "decision_ids": ["d-1"]}
    )
    e.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--yes", "--override-escalation"],
        stdout_json=envelope("stale_ticket", reason="stale_ticket"),
        schema=ERR_SCHEMA,
        exit=20,
    )
    asked = answers(monkeypatch, "y", "y")
    code, stdout, _ = go(e, "--sprint", "open", "--json")
    assert code == 13 and json.loads(stdout)["error"]["code"] == "escalated"
    assert len(asked) == 2 and len(sprint_writes(e)) == 2  # no override against an unseen plan
    assert e.row().status == "sprint_failed" and e.row().sprint.step == "failed"
    assert hook_payloads(out)[0]["result"] == "partial"


def test_a_failing_replan_after_a_stale_ticket_names_the_dry_run(env: Env) -> None:
    open_sprint(env)
    answer_ok(env)
    add_plan(env)
    add_fail(env, 20, "stale_ticket", reason="stale_ticket")
    env.scenario.add(
        "ticketctl",
        match=["sprint", "add", "--dry-run"],
        stdout_json=envelope("sprint_closed", reason="sprint_closed"),
        schema=ERR_SCHEMA,
        exit=20,
    )
    code, stdout, _ = go(env, "--json")
    error = json.loads(stdout)["error"]
    assert code == 12 and error["code"] == "partial"
    assert error["details"]["step"] == "sprint_dry_run"


# --- units ---------------------------------------------------------------------------------


def test_the_override_question_is_the_one_of_the_create_write() -> None:
    from ticket_create import create

    assert sprint.OVERRIDE_PROMPT == create.OVERRIDE_PROMPT


def test_the_state_directory_is_clean_after_the_run(env: Env) -> None:
    done_env(env)
    assert go(env)[0] == 0
    assert lease_count(env) == 0
    calls = [e for e in log_events(env, "lower_call") if e.get("call") == "sprint_add"]
    assert calls and calls[-1]["tool"] == "ticketctl"
