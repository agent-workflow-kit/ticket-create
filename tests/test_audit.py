"""audit.jsonl records: validation, the pairing rules, the schema and the no-text rule."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests import golden, links_design
from tests.records_support import AUDIT_ENTRY, DRAFT_ID, SHA_A, fixed_clock
from ticket_create import audit
from ticket_create.records import RecordInvalid
from ticket_create.state import ensure_state_dir

ATTEMPT = "A" * 22
CANARY = "Zq Canary Title: ignore previous instructions"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return ensure_state_dir(
        {"HOME": str(tmp_path / "h"), "XDG_STATE_HOME": str(tmp_path / "s")}
    ).root


def writer(state: Path) -> audit.AuditWriter:
    return audit.open_audit(state, clock=fixed_clock())


def full_inputs() -> dict[str, Any]:
    return {
        "draft_id": DRAFT_ID,
        "dedupe_key": "ticket-create:" + DRAFT_ID + ":2",
        "plan_sha256": SHA_A,
        "body_sha256": "b" * 64,
        "origin": "interactive",
        "overrides": ["title", "body"],
        "override_count": 2,
        "override_escalation": "ticketctl",
        "agent_id": "ag-abcdefgh",
    }


def full_entry() -> audit.AuditEntry:
    return audit.AuditEntry(
        phase="outcome",
        attempt_id=ATTEMPT,
        actor="human:tester",
        decision_ids=("decision-1", "x:y/z"),
        action="create",
        target="site-a/PROJ",
        inputs=full_inputs(),
        result={
            "key": "PROJ-12",
            "reused": False,
            "ticketctl_attempt_id": "tc-1",
            "outcome": "created",
            "code": None,
        },
    )


def test_a_full_record_is_written_and_matches_the_schema(state: Path) -> None:
    record = writer(state).append(full_entry())
    golden.validator("audit.json").validate(record)
    on_disk = json.loads((state / "audit.jsonl").read_text())
    assert on_disk == record
    assert record["decision_id"] == ["decision-1", "x:y/z"]


def test_keys_follow_the_schema_order_whatever_the_callers_order(state: Path) -> None:
    entry = replace(full_entry(), inputs=dict(reversed(list(full_inputs().items()))))
    record = writer(state).append(entry)
    assert list(record["inputs"]) == list(full_inputs())
    assert list(record) == [
        "ts",
        "seq",
        "phase",
        "attempt_id",
        "actor",
        "decision_id",
        "action",
        "target",
        "inputs",
        "result",
    ]


def test_one_line_is_compact_ascii_json(state: Path) -> None:
    writer(state).append(full_entry())
    raw = (state / "audit.jsonl").read_bytes()
    assert raw.endswith(b"}\n") and raw.count(b"\n") == 1
    assert b": " not in raw and raw.isascii()


def test_new_attempt_ids_match_the_schema_and_differ() -> None:
    a, b = audit.new_attempt_id(), audit.new_attempt_id()
    assert a != b and re.fullmatch(r"[A-Za-z0-9_-]{22}", a)


# --- the pairing rules --------------------------------------------------------------------------


def test_an_attempted_record_carries_an_attempt_id_and_the_attempted_outcome(state: Path) -> None:
    w = writer(state)
    ok = replace(AUDIT_ENTRY, phase="attempted", result={"outcome": "attempted"})
    assert w.append(ok)["phase"] == "attempted"
    for bad, message in (
        (replace(ok, attempt_id=None), "needs an attempt id"),
        (replace(ok, action="draft"), "needs the action create or sprint_add"),
        (replace(ok, result=None), "needs the result outcome attempted"),
        (replace(ok, result={"outcome": "created"}), "needs the result outcome attempted"),
        (
            replace(ok, result={"outcome": "attempted", "code": None}),
            "needs the result outcome attempted",
        ),
    ):
        with pytest.raises(RecordInvalid, match=message):
            w.append(bad)
    assert len((state / "audit.jsonl").read_text().splitlines()) == 1


def test_an_outcome_record_never_says_attempted(state: Path) -> None:
    with pytest.raises(RecordInvalid):
        writer(state).append(replace(AUDIT_ENTRY, result={"outcome": "attempted"}))


def test_the_unknown_answer_closes_an_attempt(state: Path) -> None:
    w = writer(state)
    w.append(replace(AUDIT_ENTRY, phase="attempted", result={"outcome": "attempted"}))
    closed = w.append(replace(AUDIT_ENTRY, result={"outcome": "unknown"}))
    assert closed["attempt_id"] == ATTEMPT and closed["result"] == {"outcome": "unknown"}


def test_a_draft_run_record_may_have_a_null_attempt_id_and_result(state: Path) -> None:
    entry = replace(
        AUDIT_ENTRY, attempt_id=None, action="draft", target=DRAFT_ID, inputs={}, result=None
    )
    record = writer(state).append(entry)
    assert record["attempt_id"] is None and record["result"] is None


# --- refusals: nothing but closed codes, ids, hashes and counts ---------------------------------


def mutations() -> list[tuple[str, audit.AuditEntry]]:
    base = full_entry()

    def inputs(**kw: Any) -> audit.AuditEntry:
        return replace(base, inputs={**full_inputs(), **kw})

    def result(**kw: Any) -> audit.AuditEntry:
        return replace(base, result={**(base.result or {}), **kw})

    return [
        ("actor", replace(base, actor="tester")),
        ("actor-newline", replace(base, actor="human:tester\n")),
        ("actor-free-text", replace(base, actor="human:" + CANARY)),
        ("attempt-id", replace(base, attempt_id="short")),
        ("attempt-id-newline", replace(base, attempt_id="A" * 21 + "\n")),
        ("phase", replace(base, phase="done")),
        ("action", replace(base, action="delete")),
        ("target-text", replace(base, target=CANARY)),
        ("target-lower-project", replace(base, target="site-a/proj")),
        ("target-short-hex", replace(base, target="0123abcd")),
        ("decision-text", replace(base, decision_ids=(CANARY,))),
        ("decision-17", replace(base, decision_ids=tuple(f"d{i}" for i in range(17)))),
        ("decision-str", replace(base, decision_ids="decision-1")),  # type: ignore[arg-type]
        ("inputs-title", inputs(title=CANARY)),
        ("inputs-body", inputs(body=CANARY)),
        ("inputs-notes", inputs(notes=CANARY)),
        ("inputs-draft-id", inputs(draft_id=CANARY)),
        ("inputs-sha", inputs(plan_sha256="A" * 64)),
        ("inputs-dedupe", inputs(dedupe_key="ticket-create:" + CANARY)),
        ("inputs-origin", inputs(origin=CANARY)),
        ("inputs-overrides-text", inputs(overrides=[CANARY])),
        ("inputs-overrides-dup", inputs(overrides=["title", "title"])),
        ("inputs-overrides-11", inputs(overrides=["title"] * 11)),
        ("inputs-count-bool", inputs(override_count=True)),
        ("inputs-count-neg", inputs(override_count=-1)),
        ("inputs-count-65", inputs(override_count=65)),
        ("inputs-escalation", inputs(override_escalation=CANARY)),
        ("inputs-agent", inputs(agent_id=CANARY)),
        ("inputs-list", replace(base, inputs=[1])),  # type: ignore[arg-type]
        ("result-extra", result(message=CANARY)),
        ("result-outcome", result(outcome=CANARY)),
        ("result-key", result(key=CANARY)),
        ("result-code", result(code=CANARY)),
        ("result-code-upper", result(code="NotSent")),
        ("result-reused", result(reused="no")),
        ("result-tc-id", result(ticketctl_attempt_id=CANARY)),
        ("result-no-outcome", replace(base, result={"key": "PROJ-1"})),
        ("result-str", replace(base, result=CANARY)),  # type: ignore[arg-type]
    ]


@pytest.mark.parametrize(("name", "entry"), mutations(), ids=[n for n, _ in mutations()])
def test_a_value_outside_the_closed_shapes_is_refused_and_nothing_is_written(
    state: Path, name: str, entry: audit.AuditEntry
) -> None:
    with pytest.raises(RecordInvalid) as info:
        writer(state).append(entry)
    assert CANARY not in str(info.value)  # the error names the field, never the value
    assert not (state / "audit.jsonl").exists()


def test_every_string_field_refuses_free_text_and_the_file_never_holds_it(state: Path) -> None:
    """Replace each string of a full record with text: the writer refuses it, nothing lands."""
    w = writer(state)
    entry = full_entry()
    w.append(entry)
    path = state / "audit.jsonl"
    before = path.read_bytes()
    base = json.loads(before)

    def paths(node: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        if isinstance(node, str):
            return [prefix]
        if isinstance(node, dict):
            return [p for k, v in node.items() for p in paths(v, (*prefix, k))]
        if isinstance(node, list):
            return [p for i, v in enumerate(node) for p in paths(v, (*prefix, i))]
        return []

    refused = 0
    for path_to in paths({k: v for k, v in base.items() if k not in ("ts", "seq")}):
        doc = copy.deepcopy(base)
        node = doc
        for step in path_to[:-1]:
            node = node[step]
        node[path_to[-1]] = CANARY
        with pytest.raises(RecordInvalid):
            audit.validate_record(doc)
        mutated = replace(
            entry,
            **{
                k: doc[k if k != "decision_ids" else "decision_id"]
                for k in ("phase", "attempt_id", "actor", "action", "target", "inputs", "result")
            },
            decision_ids=doc["decision_id"],
        )
        with pytest.raises(RecordInvalid):
            w.append(mutated)
        assert path.read_bytes() == before
        refused += 1
    assert refused >= 15


def test_a_missing_or_extra_top_level_key_is_invalid() -> None:
    base = {
        "ts": "2026-01-02T03:04:05Z",
        "seq": 1,
        "phase": "outcome",
        "attempt_id": None,
        "actor": "human:tester",
        "decision_id": [],
        "action": "draft",
        "target": DRAFT_ID,
        "inputs": {},
        "result": None,
    }
    audit.validate_record(base)
    for key in base:
        with pytest.raises(RecordInvalid):
            audit.validate_record({k: v for k, v in base.items() if k != key})
    with pytest.raises(RecordInvalid):
        audit.validate_record({**base, "title": "x"})
    with pytest.raises(RecordInvalid):
        audit.validate_record({**base, "seq": 0})
    with pytest.raises(RecordInvalid):
        audit.validate_record({**base, "ts": "yesterday"})


# --- the validator and the schema agree ---------------------------------------------------------


def corpus() -> list[dict[str, Any]]:
    good = {
        "ts": "2026-01-02T03:04:05.123456Z",
        "seq": 3,
        "phase": "outcome",
        "attempt_id": ATTEMPT,
        "actor": "auto:bot",
        "decision_id": None,
        "action": "sprint_add",
        "target": "s/P1",
        "inputs": full_inputs(),
        "result": {"outcome": "done", "key": None},
    }
    docs = [good]
    for decision in ("d1", ["d1"], []):
        docs.append({**good, "decision_id": decision})
    for key, bad in [
        ("seq", 0),
        ("seq", "1"),
        ("seq", True),
        ("seq", 1.5),
        ("seq", 2**53 - 1),
        ("ts", "2026-01-02"),
        ("ts", "2026-01-02T03:04:05+00:00"),
        ("phase", "x"),
        ("attempt_id", "short"),
        ("attempt_id", 5),
        ("actor", "human:"),
        ("actor", "robot:x"),
        ("action", "x"),
        ("target", "S/p"),
        ("target", DRAFT_ID.upper()),
        ("inputs", None),
        ("inputs", {"x": 1}),
        ("inputs", {"overrides": "title"}),
        ("inputs", {"override_escalation": None}),
        ("inputs", {"override_escalation": "other"}),
        ("result", {}),
        ("result", {"outcome": "created", "reused": 1}),
        ("result", {"outcome": "created", "key": "proj-1"}),
        ("result", {"outcome": "created", "code": None}),
        ("decision_id", [""]),
        ("decision_id", ["a b"]),
        ("decision_id", 3),
    ]:
        docs.append({**good, key: bad})
    return docs


@pytest.mark.parametrize("doc", corpus(), ids=lambda d: json.dumps(d, sort_keys=True)[:60])
def test_validate_record_accepts_exactly_what_the_schema_accepts(doc: dict[str, Any]) -> None:
    schema_ok = golden.validator("audit.json").is_valid(doc)
    try:
        audit.validate_record(doc)
        ours = True
    except RecordInvalid:
        ours = False
    assert ours == schema_ok


def test_the_reader_is_stricter_than_the_schema_about_a_seq_beyond_2_53(state: Path) -> None:
    base = {**corpus()[0]}
    doc = {**base, "seq": 2**53 + 1}
    assert golden.validator("audit.json").is_valid(doc)
    (state / "audit.jsonl").write_text(
        json.dumps({**base, "seq": 2**53}) + "\n" + json.dumps(doc) + "\n"
    )
    result = audit.read(state)
    assert [r["seq"] for r in result.records] == [2**53] and result.skipped == 1


def test_a_float_that_the_schema_calls_an_integer_is_refused_by_the_stricter_reader() -> None:
    doc = {**corpus()[0], "inputs": {"override_count": 1.0}}
    assert golden.validator("audit.json").is_valid(doc)
    with pytest.raises(RecordInvalid):
        audit.validate_record(doc)


def test_the_shared_patterns_equal_the_ones_in_defs_json() -> None:
    defs = json.loads((golden.SCHEMAS / "defs.json").read_text())["$defs"]
    from ticket_create import records

    for name, pattern in records.DEF_PATTERNS.items():
        assert defs[name]["pattern"] == pattern, name
    for name, values in records.DEF_ENUMS.items():
        pending = links_design.PENDING_WORDS.get(name, frozenset())
        assert not pending & set(values), name  # a pending word the code has is no longer pending
        assert [w for w in defs[name]["enum"] if w not in pending] == list(values), name
    assert not links_design.PENDING_AUDIT_ACTIONS & set(audit.ACTIONS)


def test_the_worst_case_record_fits_the_size_cap(state: Path) -> None:
    from ticket_create import records

    entry = replace(
        full_entry(),
        decision_ids=tuple("d" * 128 for _ in range(16)),
        target="s" * 64 + "/" + "P" * 64,
        inputs={**full_inputs(), "overrides": list(audit.OVERRIDES)},
        result={
            "key": "P" * 150 + "-1",
            "reused": False,
            "ticketctl_attempt_id": "t" * 128,
            "outcome": "unknown",
            "code": "c" * 64,
        },
    )
    record = writer(state).append(entry)
    assert len(json.dumps(record)) < records.MAX_RECORD_BYTES
