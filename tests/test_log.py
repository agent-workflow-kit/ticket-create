"""log.jsonl records: the closed event vocabulary, validation and the lease wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.records_support import DRAFT_ID, SHA_A, fixed_clock
from ticket_create import lease, log
from ticket_create.records import RecordInvalid
from ticket_create.state import ensure_state_dir, open_store

CANARY = "Zq Canary Body: do something else"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return ensure_state_dir(
        {"HOME": str(tmp_path / "h"), "XDG_STATE_HOME": str(tmp_path / "s")}
    ).root


def writer(state: Path) -> log.LogWriter:
    return log.open_log(state, clock=fixed_clock())


EVENTS: dict[str, dict[str, Any]] = {
    "command": {
        "command": "draft",
        "exit_code": 0,
        "duration_ms": 12,
        "draft_id": DRAFT_ID,
        "plan_sha256": SHA_A,
        "artifact_sha256": SHA_A,
        "counts": {"warnings": 1},
    },
    "hook_result": {
        "hook": "pre-draft",
        "object_id": DRAFT_ID,
        "exit_code": None,
        "duration_ms": 3,
        "timed_out": True,
        "async": False,
        "vetoed": False,
        "decision_ids": ["d1"],
    },
    "lower_call": {
        "tool": "agent-spawn",
        "call": "launch",
        "exit_code": 1,
        "duration_ms": 5,
        "draft_id": DRAFT_ID,
    },
    "session": {
        "draft_id": DRAFT_ID,
        "agent_id": "ag-abcdefgh",
        "phase": "launch",
        "outcome": "timeout",
        "end_reason": "wall_clock",
    },
    "draft_state": {"draft_id": DRAFT_ID, "from": None, "to": "ready", "reason": "artifact_ok"},
    "lease": {"draft_id": DRAFT_ID, "action": "stalled"},
    "warning": {"code": "sprint_add_failed", "draft_id": DRAFT_ID, "key": "PROJ-1"},
}


def test_the_vocabulary_is_the_one_in_the_schema() -> None:
    schema = json.loads((golden.SCHEMAS / "log.json").read_text())
    names = {branch["properties"]["event"]["const"] for branch in schema["oneOf"]}
    assert set(log.EVENTS) == names == set(EVENTS)


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_every_event_is_written_and_matches_the_schema(state: Path, event: str) -> None:
    record = writer(state).append(event, level="info", **EVENTS[event])
    golden.validator("log.json").validate(record)
    assert json.loads((state / "log.jsonl").read_text()) == record
    assert list(record)[:4] == ["ts", "seq", "level", "event"]


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_the_optional_fields_may_be_left_out(state: Path, event: str) -> None:
    required = log.EVENTS[event].required
    fields = {k: v for k, v in EVENTS[event].items() if k in required}
    record = writer(state).append(event, level="debug", **fields)
    golden.validator("log.json").validate(record)


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_a_missing_required_field_is_refused(state: Path, event: str) -> None:
    for name in log.EVENTS[event].required:
        fields = {k: v for k, v in EVENTS[event].items() if k != name}
        with pytest.raises(RecordInvalid):
            writer(state).append(event, level="info", **fields)
    assert not (state / "log.jsonl").exists()


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_free_text_is_refused_in_every_string_field(state: Path, event: str) -> None:
    for name, value in EVENTS[event].items():
        if not isinstance(value, str):
            continue
        with pytest.raises(RecordInvalid) as info:
            writer(state).append(event, level="info", **{**EVENTS[event], name: CANARY})
        assert CANARY not in str(info.value)
    assert not (state / "log.jsonl").exists()


def test_unknown_events_levels_and_fields_are_refused(state: Path) -> None:
    w = writer(state)
    with pytest.raises(RecordInvalid):
        w.append("note", level="info", code="x")
    with pytest.raises(RecordInvalid):
        w.append("warning", level="loud", code="x")
    with pytest.raises(RecordInvalid):
        w.append("warning", level="warn", code="x", message=CANARY)
    with pytest.raises(RecordInvalid):
        w.append("warning", **{"level": "warn", "code": "x", "seq": 5})
    with pytest.raises(RecordInvalid):
        w.append("warning", level="warn", code="x", seq=99)
    assert not (state / "log.jsonl").exists()


def test_counts_are_codes_to_non_negative_integers_with_a_bounded_size(state: Path) -> None:
    w = writer(state)
    base = {"command": "list", "exit_code": 0, "duration_ms": 1}
    for bad in ({"A b": 1}, {"x": -1}, {"x": True}, {"x": 1.5}, {f"k{i}": 1 for i in range(33)}):
        with pytest.raises(RecordInvalid):
            w.append("command", level="info", counts=bad, **base)
    w.append("command", level="info", counts={f"k{i}": 1 for i in range(32)}, **base)


def test_integers_reject_booleans_and_floats(state: Path) -> None:
    w = writer(state)
    for bad in (True, 1.0, "1", -1, 256):
        with pytest.raises(RecordInvalid):
            w.append("command", level="info", command="list", exit_code=bad, duration_ms=1)


def test_the_log_is_not_synced_and_is_best_effort_on_request(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = writer(state)
    (state / "log.jsonl").mkdir()
    assert w.try_append("warning", level="warn", code="x") is False
    (state / "log.jsonl").rmdir()
    assert w.try_append("warning", level="warn", code="x") is True
    with pytest.raises(RecordInvalid):  # a bug in the caller is never hidden
        w.try_append("warning", level="warn", code=CANARY)


def test_the_worst_case_record_fits_the_size_cap(state: Path) -> None:
    from ticket_create import records

    fields = {**EVENTS["command"], "counts": {f"{'k' * 60}{i:03d}": 10**15 for i in range(32)}}
    record = writer(state).append("command", level="info", **fields)
    assert len(json.dumps(record)) < records.MAX_RECORD_BYTES


# --- the lease events ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "level"),
    [
        ("acquired", "info"),
        ("released", "info"),
        ("taken_over", "warn"),
        ("lost", "warn"),
        ("stalled", "warn"),
    ],
)
def test_the_lease_callback_logs_each_event(state: Path, action: str, level: str) -> None:
    log.lease_callback(writer(state))(action, DRAFT_ID)
    record = json.loads((state / "log.jsonl").read_text())
    golden.validator("log.json").validate(record)
    assert (record["event"], record["action"], record["level"]) == ("lease", action, level)
    assert record["draft_id"] == DRAFT_ID


def test_a_real_lease_acquire_and_release_land_in_the_log(state: Path, tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "h"), "XDG_STATE_HOME": str(tmp_path / "s")}
    callback = log.lease_callback(writer(state))
    with open_store(env) as store:
        got = lease.acquire(store, DRAFT_ID, opener=lambda: open_store(env), on_event=callback)
        got.release(store.conn)
    lines = [json.loads(line) for line in (state / "log.jsonl").read_text().splitlines()]
    assert [(r["seq"], r["action"], r["draft_id"]) for r in lines] == [
        (1, "acquired", DRAFT_ID),
        (2, "released", DRAFT_ID),
    ]


def test_a_failing_log_never_changes_the_lease(state: Path, tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "h"), "XDG_STATE_HOME": str(tmp_path / "s")}
    (state / "log.jsonl").symlink_to(tmp_path / "elsewhere")
    callback = log.lease_callback(writer(state))
    with open_store(env) as store:
        got = lease.acquire(store, DRAFT_ID, opener=lambda: open_store(env), on_event=callback)
        got.release(store.conn)
    assert not (tmp_path / "elsewhere").exists()
