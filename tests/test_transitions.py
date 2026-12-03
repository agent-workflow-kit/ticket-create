"""The draft state machine T1 to T19 (docs/interface.md, Transitions).

The table-driven part is generated from the interface text: every row of the Transitions
table becomes one case per allowed source status, and every (status, transition) pair the
table does not allow becomes a negative case. A drift test pins the module's data table to
the interface, so editing either side alone fails.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts, transitions
from ticket_create.drafts import (
    ArtifactRef,
    Draft,
    Failure,
    Link,
    Seed,
    Sprint,
    get_draft,
    insert_attempt,
    insert_draft,
    resolve_attempt,
    rest_status,
    update_draft,
)
from ticket_create.errors import EXIT_CODES, REASONS
from ticket_create.state import StateError, Store, open_store
from ticket_create.transitions import (
    NO_LEASE,
    TABLE,
    Applied,
    ArtifactContent,
    LostRace,
    NoSuchDraft,
    Refused,
    Spec,
    UndefinedTransition,
)

ROOT = Path(__file__).parent.parent
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")

LINK_ROWS = {f"T{n}" for n in range(20, 27)}
D0 = "0123456789abcdef0123456789abcdef"
D1 = "fedcba9876543210fedcba9876543210"
NOW = "2026-01-02T03:04:05.123456Z"
SHA = "a" * 64
STATUSES = sorted(drafts.STATUSES)
TOK0 = "a0" * 16
TOK1 = "a1" * 16
TOK_NEW = "b0" * 16
TOK_A = "b1" * 16
TOK_B = "b2" * 16
TOK_3 = "b3" * 16
TOK_OTHER = "c0" * 16
FAR = "9999-01-01T00:00:00.000000Z"


def apply(conn: sqlite3.Connection, draft_id: str, tid: str, **kw: Any) -> Applied:
    """``transitions.apply`` with the explicit no-op lease the tests pass on purpose."""
    kw.setdefault("check_lease", NO_LEASE)
    if tid == "T5":
        kw.setdefault("run_token", TOK0)
    return transitions.apply(conn, draft_id, tid, **kw)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}


@pytest.fixture
def store(env: dict[str, str]) -> Iterator[Store]:
    with open_store(env) as s:
        yield s


# --- the interface table, parsed ---------------------------------------------------


@dataclass(frozen=True)
class DocRow:
    id: str
    sources: frozenset[str] | None  # None: "none" (no row yet)
    targets: frozenset[str]
    event: str
    attempts: str
    outcomes: frozenset[str]
    generation: str
    resolves_others: bool = False


_T2_FROM = "the `drafting` row T1 just wrote, untouched since"
_ANY_FROM = r"any status(?:, when the draft is not (?:locked or )?live)?"
_FROM_NOISE = ("(orphan)", "(from T10)")
_TO_WORDS = drafts.STATUSES | {"rest_status", "failure"}
_OUTCOMES = frozenset({"created", "reused", "failed", "unknown"})
# Phrases of a notes cell that name an outcome without describing an attempt rule.
_NOTES_PHRASES = (
    "kept as `failed`",
    "`draft_not_ready` for `unknown`",
    "the `already_created` state",
)
_ATTEMPT_ONE = r"^attempt `(created|reused|failed)`(?: or `(created|reused|failed)`)?"
_ATTEMPT_INSERT = r"attempt inserted with outcome `(unknown)`"
_ATTEMPT_ALL = r"every `unknown` attempt of the current generation becomes `(reused)`"
_ATTEMPT_OTHERS = (
    r"every other `unknown` attempt of the same generation becomes `reused` with the same key"
)
_ATTEMPT_STAYS = r"attempt stays `unknown`"


def _tokens(cell: str) -> set[str]:
    return set(re.findall(r"`([^`]*)`", cell))


def _doc_sources(src: str, rows: dict[str, DocRow]) -> frozenset[str] | None:
    if src == "none":
        return None
    if src == _T2_FROM:
        return frozenset({"drafting"})
    if src == "the states of T3":
        sources = rows["T3"].sources
        assert sources is not None
        return sources
    if re.fullmatch(_ANY_FROM, src):
        return frozenset(drafts.STATUSES)
    rest = src
    for noise in _FROM_NOISE:
        rest = rest.replace(noise, "")
    tokens = _tokens(src)
    assert tokens <= drafts.STATUSES, f"unknown word in a From cell: {src!r}"
    assert not re.sub(r"`[^`]*`|[ ,;]", "", rest), f"unrecognised From cell: {src!r}"
    return frozenset(tokens)


def _doc_targets(dst: str) -> frozenset[str]:
    tokens = _tokens(dst)
    assert tokens <= _TO_WORDS, f"unknown word in a To cell: {dst!r}"
    targets = tokens & (drafts.STATUSES | {"rest_status"})
    if dst.startswith("unchanged"):
        targets.add("unchanged")
    if dst.startswith(("none", "row deleted")):
        targets.add("deleted")
    return frozenset(targets)


def _doc_attempts(notes: str, dst: str, tid: str) -> tuple[str, frozenset[str]]:
    """The attempt rule and the outcomes the notes cell states; unknown phrasing fails."""
    rest = notes
    for phrase in _NOTES_PHRASES:
        rest = rest.replace(phrase, "")
    kind, outcomes = "none", set[str]()
    for regex, name in (
        (_ATTEMPT_INSERT, "insert"),
        (_ATTEMPT_ONE, "resolve_one"),
        (_ATTEMPT_ALL, "resolve_all"),
        (_ATTEMPT_STAYS, "none"),
    ):
        found = re.search(regex, rest)
        if found is not None:
            assert kind == "none", f"two attempt rules in the notes of {tid}"
            kind = name
            outcomes |= {g for g in found.groups() if g}
            rest = rest.replace(found.group(0), "")
    if kind == "resolve_one" and re.search(_ATTEMPT_OTHERS, rest):
        outcomes.add("reused")
        rest = re.sub(_ATTEMPT_OTHERS, "", rest)
    left = _tokens(rest) & _OUTCOMES
    assert not left, f"{tid}: an attempt outcome the parser does not understand: {sorted(left)}"
    if dst.startswith("row deleted"):
        kind = "delete"
    if kind == "none":
        outcomes = set()
    return kind, frozenset(outcomes)


def _doc_generation(notes: str, tid: str) -> str:
    plus = re.findall(r"plus ([0-9]+)", notes)
    assert all(n == "1" for n in plus), f"{tid}: generation moves by one only"
    if "`--again`" not in notes:
        assert not plus, f"{tid}: a generation change needs --again"
        return "same"
    if plus:
        return "plus_one_under_again"
    assert "unchanged" in notes, f"{tid}: --again named without a generation rule"
    return "same"


def parse_table(text: str = INTERFACE) -> dict[str, DocRow]:
    rows: dict[str, DocRow] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"\| (T[0-9]+) \|(.*)\|", line)
        if match is None:
            continue
        cells = [c.strip() for c in match.group(2).split("|")]
        assert len(cells) == 4, line
        src, event, dst, notes = cells
        assert event, line
        tid = match.group(1)
        if tid in LINK_ROWS:  # T20 to T26: compared with the table by the link pins
            continue
        attempts, outcomes = _doc_attempts(notes, dst, tid)
        rows[tid] = DocRow(
            tid,
            _doc_sources(src, rows),
            _doc_targets(dst),
            event,
            attempts,
            outcomes,
            _doc_generation(notes, tid),
            re.search(_ATTEMPT_OTHERS, notes) is not None,
        )
    return rows


def check_drift(doc: dict[str, DocRow], table: dict[str, Spec]) -> None:
    assert list(table) == list(doc)
    for tid, row in doc.items():
        spec = table[tid]
        assert spec.targets == row.targets, tid
        if row.sources is None:  # T1 has no row yet
            assert spec.sources == frozenset(), tid
        else:
            assert spec.sources == row.sources, tid
        assert spec.attempts == row.attempts, tid
        assert spec.outcomes == row.outcomes, tid
        assert spec.generation == row.generation, tid
        assert spec.resolves_others == row.resolves_others, tid


DOC = parse_table()


def test_the_interface_table_has_the_rows_t1_to_t19_in_order() -> None:
    assert list(DOC) == [f"T{n}" for n in range(1, 20)]
    assert set(TABLE) - set(DOC) == LINK_ROWS  # T20 to T26 are the link step's (D-38)
    for row in DOC.values():
        assert row.targets, row.id
        assert row.sources is None or row.sources, row.id


def test_the_data_table_matches_the_interface_table() -> None:
    check_drift(DOC, {tid: TABLE[tid] for tid in DOC})


def _mutated(old: str, new: str) -> str:
    assert INTERFACE.count(old) == 1, old
    return INTERFACE.replace(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "attempt `failed`; the screen shows", "attempt `created`; the screen shows", id="t12"
        ),
        pytest.param("plus 1, `created_key`", "plus 2, `created_key`", id="t10-plus-2"),
        pytest.param(
            "| T19 | any status, when", "| T19 | any status except `failed`, when", id="t19-except"
        ),
        pytest.param(
            "| T5 | `drafting`, `ready` |", "| T5 | `drafting`, `foo`, `ready` |", id="unknown-from"
        ),
        pytest.param(
            "| T4 | the states of T3 |", "| T4 | the states of T3 plus nothing |", id="t3-plus"
        ),
        pytest.param(
            "| `ready` | content replaced", "| `ready` or `foo` | content replaced", id="unknown-to"
        ),
        pytest.param(
            "current generation becomes `reused`",
            "current generation becomes `failed`",
            id="t15-outcome",
        ),
        pytest.param("with the same key", "with the same key and `--again`", id="t11-again"),
        pytest.param(
            "every other `unknown` attempt of the same generation becomes `reused` "
            "with the same key, ",
            "",
            id="t11-drops-the-others-clause",
        ),
    ],
)
def test_a_changed_interface_table_fails_the_drift_test(old: str, new: str) -> None:
    with pytest.raises(AssertionError):
        check_drift(parse_table(_mutated(old, new)), TABLE)


# --- builders ---------------------------------------------------------------------


def content(**kw: Any) -> ArtifactContent:
    args: dict[str, Any] = {
        "type": "Task",
        "title": "A title",
        "body_md": "A body",
        "sha256": "c" * 64,
        "size": 12,
    }
    args.update(kw)
    return ArtifactContent(**args)


def build(
    store: Store,
    status: str,
    draft_id: str = D0,
    *,
    seed: Seed | None = None,
    origin: str = "interactive",
    run_token: str = TOK0,
) -> Draft:
    """A stored draft in ``status``, built from the data-layer primitives (not the machine)."""
    conn = store.conn
    insert_draft(
        conn,
        draft_id=draft_id,
        origin=origin,
        site="main",
        project="PROJ",
        run_token=run_token,
        seed=seed,
        now=NOW,
    )
    if status == "drafting":
        return _get(store, draft_id)
    if status == "failed":
        update_draft(conn, draft_id, {"status": "failed", "failure": Failure("outcome", "killed")})
        return _get(store, draft_id)
    if status == "abandoned":
        update_draft(conn, draft_id, {"status": "abandoned"})
        return _get(store, draft_id)
    update_draft(
        conn,
        draft_id,
        {
            "status": "ready",
            "type": "Task",
            "title": "Stored title",
            "body_md": "Stored body",
            "artifact": ArtifactRef("d" * 64, 11),
        },
    )
    if status == "unknown":
        insert_attempt(conn, draft_id, plan_sha256=SHA, body_sha256="b" * 64, now=NOW)
        update_draft(conn, draft_id, {"status": "unknown"})
    elif status in ("created", "sprint_failed", "links_failed"):
        insert_attempt(conn, draft_id, plan_sha256=SHA, body_sha256="b" * 64, now=NOW)
        resolve_attempt(conn, draft_id, 1, "created", ticket_key="PROJ-1")
        changes: dict[str, object] = {
            "status": status,
            "created_key": "PROJ-1",
            "created_url": "https://example.test/PROJ-1",
        }
        if status == "sprint_failed":
            changes["sprint"] = Sprint(selector="open", step="pending")
        if status == "links_failed":
            changes["links"] = (Link("Blocks", "outward", "PROJ-2", "pending"),)
        update_draft(conn, draft_id, changes)
    return _get(store, draft_id)


def _get(store: Store, draft_id: str = D0) -> Draft:
    got = get_draft(store.conn, draft_id)
    assert got is not None
    return got


def unchanged(store: Store, before: Draft) -> None:
    assert get_draft(store.conn, before.draft_id) == before
    assert not store.conn.in_transaction


# --- the generated cases: one per row and source status ------------------------------


def _inputs(tid: str, status: str | None) -> dict[str, Any]:
    again = status in ("created", "sprint_failed")
    table: dict[str, dict[str, Any]] = {
        "T1": {"origin": "interactive", "site": "main", "project": "PROJ", "run_token": TOK1},
        "T2": {"run_token": TOK0},
        "T3": {"run_token": TOK_NEW},
        "T4": {},
        "T5": {"content": content(), "run_token": TOK0},
        "T6": {"failure": Failure("outcome", "killed")},
        "T7": {},
        "T8": {},
        "T9": {"edits": {"title": "Edited title"}},
        "T10": {"plan_sha256": SHA, "again": again},
        "T11": {"attempt_n": 1, "outcome": "created", "ticket_key": "PROJ-7"},
        "T12": {"attempt_n": 1},
        "T13": {"attempt_n": 1},
        "T14": {"attempt_n": 1},
        "T15": {"ticket_key": "PROJ-7", "again": status in ("created", "sprint_failed")},
        "T16": {"step": "failed"},
        "T17": {"succeeded": True},
        "T18": {"live": False},
        "T19": {"live": False, "locked": False, "cutoff": FAR},
        "T20": {"attempt_n": 1, "outcome": "created", "ticket_key": "PROJ-7"},
        "T21": {"ticket_key": "PROJ-7", "again": True},
        "T22": {"n": 1, "step": "done"},
        "T23": {"links": ()},
        "T24": {"edits": {"title": "Edited title"}},
        "T25": {"plan_sha256": SHA, "again": True},
        "T26": {},
    }
    return table[tid]


def _cases() -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for tid, doc in DOC.items():
        if tid == "T1":
            out.append((tid, None))
        elif tid == "T2":
            out.append((tid, "drafting"))
        else:
            assert doc.sources is not None
            out += [(tid, s) for s in sorted(doc.sources)]
    return out


def _negatives() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for tid, spec in TABLE.items():
        out += [(tid, s) for s in STATUSES if s not in spec.sources]
    return out


Change = tuple[dict[str, object], list[tuple[int, int, str, str | None]], bool]


def _view(row: Draft) -> list[tuple[int, int, str, str | None]]:
    return [(a.n, a.generation, a.outcome, a.ticket_key) for a in row.attempts]


def _resolved(
    before: Draft, outcomes: dict[int, tuple[str, str | None]]
) -> list[tuple[int, int, str, str | None]]:
    out = []
    for n, gen, outcome, key in _view(before):
        if n in outcomes and outcome == "unknown" and gen == before.generation:
            outcome, key = outcomes[n]
        out.append((n, gen, outcome, key))
    return out


def _expected(tid: str, status: str, before: Draft) -> Change | None:
    """What the interface's row does to a draft in ``status``: the changed columns, the
    attempts afterwards and whether anything is written; ``None`` when the row is deleted."""
    view = _view(before)
    if tid in ("T2", "T18", "T19"):
        return None
    if tid in ("T4", "T7", "T14"):
        return {}, view, False
    if tid == "T3":
        return (
            {"run_token": TOK_NEW, "status": "ready" if status == "ready" else "drafting"},
            view,
            True,
        )
    if tid == "T5":
        changes: dict[str, object] = {
            "status": "ready",
            "type": "Task",
            "title": "A title",
            "body_md": "A body",
            "parent": None,
            "assignee": None,
            "ticket_labels": (),
            "fields": {},
            "notes": None,
            "overrides": (),
            "warnings": (),
            "failure": None,
            "artifact": ArtifactRef("c" * 64, 12),
        }
        return changes, view, True
    if tid == "T6":
        return (
            {
                "failure": Failure("outcome", "killed"),
                "status": "ready" if before.artifact else "failed",
            },
            view,
            True,
        )
    if tid == "T9":
        return {"title": "Edited title", "overrides": ("title",)}, view, True
    if tid == "T10":
        again = status in ("created", "sprint_failed")
        gen = before.generation + (1 if again else 0)
        changes = {"status": "unknown"}
        if again:
            changes |= {"generation": gen, "created_key": None, "created_url": None}
            changes["sprint"] = Sprint()
        return changes, [*view, (len(view) + 1, gen, "unknown", None)], True
    if tid == "T11":
        changes = {"created_key": "PROJ-7", "created_url": None, "status": "created"}
        return changes, _resolved(before, {1: ("created", "PROJ-7")}), True
    if tid in ("T12", "T13"):
        return {"status": "ready"}, _resolved(before, {1: ("failed", None)}), True
    if tid == "T15":
        changes = {"created_key": "PROJ-7", "created_url": None, "status": "created"}
        if status in ("created", "sprint_failed"):  # only under --again, as T10
            changes |= {"generation": before.generation + 1, "sprint": Sprint()}
        return changes, _resolved(before, {1: ("reused", "PROJ-7")}), True
    if tid == "T16":
        return (
            {"sprint": replace(before.sprint, step="failed"), "status": "sprint_failed"},
            view,
            True,
        )
    assert tid == "T17"
    return {"sprint": replace(before.sprint, step="done"), "status": "created"}, view, True


@pytest.mark.parametrize(("tid", "status"), _cases())
def test_every_row_of_the_interface_table_has_the_effects_it_states(
    store: Store, tid: str, status: str | None
) -> None:
    if status is None:  # T1: a new row
        result = apply(store.conn, D0, tid, **_inputs(tid, status))
        row = result.draft
        assert row is not None
        assert (result.before, row.status, row.origin, row.run_token) == (
            None,
            "drafting",
            "interactive",
            TOK1,
        )
        assert (row.attempts, row.generation, row.created_key, row.failure) == ((), 0, None, None)
        assert row.updated_at == row.created_at
        assert get_draft(store.conn, D0) == row
        return
    before = build(store, status)
    if tid == "T8":  # a refusal (exit 20), not a result
        with pytest.raises(Refused) as info:
            apply(store.conn, D0, tid)
        assert (info.value.code, info.value.exit_code) == ("refused", 20)
        assert info.value.reason == (
            "draft_not_ready" if status == "unknown" else "already_created"
        )
        unchanged(store, before)
        return
    result = apply(store.conn, D0, tid, **_inputs(tid, status))
    assert isinstance(result, Applied)
    assert (result.transition, result.before) == (tid, status)
    assert not store.conn.in_transaction
    stored = get_draft(store.conn, D0)
    assert stored == result.draft
    expected = _expected(tid, status, before)
    if expected is None:
        assert stored is None
        assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
        assert result.changed
        return
    assert stored is not None
    changes, attempts, wrote = expected
    # every column not named in ``changes`` keeps its value (the seed, the identity, the key ...)
    assert replace(stored, updated_at="", attempts=()) == replace(
        before, updated_at="", attempts=(), **changes
    )
    assert _view(stored) == attempts
    assert (stored.updated_at != before.updated_at) is wrote
    assert result.changed is wrote
    # attempts are append-only: the old rows keep their identity
    old = [(a.n, a.generation, a.key, a.attempt_id, a.plan_sha256) for a in before.attempts]
    new = [(a.n, a.generation, a.key, a.attempt_id, a.plan_sha256) for a in stored.attempts]
    assert new[: len(old)] == old
    allowed = {t for t in DOC[tid].targets if t not in ("unchanged", "deleted", "rest_status")}
    if "unchanged" in DOC[tid].targets:
        allowed.add(status)
    if "rest_status" in DOC[tid].targets:
        allowed.add(rest_status(stored))
    assert stored.status in allowed


@pytest.mark.parametrize(("tid", "status"), _negatives())
def test_a_pair_the_table_does_not_allow_raises_and_changes_nothing(
    store: Store, tid: str, status: str
) -> None:
    before = build(store, status)
    with pytest.raises(UndefinedTransition) as info:
        apply(store.conn, D0, tid, **_inputs(tid, status))
    assert info.value.code == "internal"
    assert info.value.exit_code == 1
    assert info.value.reason is None
    unchanged(store, before)


def test_t1_on_an_existing_row_is_undefined_and_changes_nothing(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T1", **_inputs("T1", None))
    unchanged(store, before)


def test_an_unknown_transition_name_is_an_internal_error(store: Store) -> None:
    before = build(store, "ready")
    for name in ("T0", "T27", "t5", "", "T5 ", "T5\n", "T5;DROP", None, 5):
        with pytest.raises(UndefinedTransition):
            apply(store.conn, D0, name)  # type: ignore[arg-type]
    unchanged(store, before)


def test_a_missing_draft_is_not_found(store: Store) -> None:
    with pytest.raises(NoSuchDraft) as info:
        apply(store.conn, D1, "T5", content=content())
    assert (info.value.code, info.value.exit_code) == ("draft_not_found", 10)


def test_an_undeclared_input_raises_and_changes_nothing(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(TypeError):
        apply(store.conn, D0, "T3", run_token=TOK_NEW, status="failed")
    unchanged(store, before)


def test_apply_refuses_to_nest_in_a_caller_transaction(store: Store) -> None:
    before = build(store, "ready")
    store.conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StateError) as info:
            apply(store.conn, D0, "T3", run_token=TOK_NEW)
        assert (info.value.code, info.value.exit_code) == ("internal", 1)
        assert store.conn.in_transaction
    finally:
        store.conn.execute("ROLLBACK")
    unchanged(store, before)


# --- the lease seam ----------------------------------------------------------------


def test_a_failing_lease_check_changes_nothing(store: Store) -> None:
    before = build(store, "failed")

    def foreign(conn: sqlite3.Connection) -> None:
        raise StateError("unavailable", 12, "the lease is held by another process")

    with pytest.raises(StateError) as info:
        apply(store.conn, D0, "T3", check_lease=foreign, run_token=TOK_NEW)
    assert info.value.code == "unavailable"
    unchanged(store, before)


def test_the_lease_check_runs_inside_the_write_transaction(store: Store) -> None:
    build(store, "failed")
    seen: list[bool] = []

    def check(conn: sqlite3.Connection) -> None:
        seen.append(conn.in_transaction)

    apply(store.conn, D0, "T3", check_lease=check, run_token=TOK_NEW)
    assert seen == [True]


# --- T1, T2 ------------------------------------------------------------------------


def test_t1_writes_the_row_with_origin_seed_and_token_and_no_attempts(store: Store) -> None:
    seed = Seed(type="Bug", parent="PROJ-3", ticket_labels=("x",), has_seed=True, seed_bytes=5)
    result = apply(
        store.conn,
        D0,
        "T1",
        origin="headless",
        site="main",
        project="PROJ",
        run_token=TOK1,
        seed=seed,
        repo="host/org/repo",
        type="Bug",
    )
    row = result.draft
    assert row is not None
    assert (row.status, row.origin, row.run_token, row.attempts) == (
        "drafting",
        "headless",
        TOK1,
        (),
    )
    assert row.seed == seed
    assert row.generation == 0
    assert row.repo == "host/org/repo"


def test_t1_with_a_bad_value_writes_nothing(store: Store) -> None:
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T1", origin="sideways", site="main", project="PROJ", run_token=TOK1)
    assert get_draft(store.conn, D0) is None
    assert not store.conn.in_transaction


def test_t2_deletes_the_row_of_a_new_draft(store: Store) -> None:
    build(store, "drafting")
    result = apply(store.conn, D0, "T2", run_token=TOK0)
    assert result.draft is None
    assert get_draft(store.conn, D0) is None


def test_t2_keeps_the_row_as_failed_when_the_agent_teardown_failed(store: Store) -> None:
    build(store, "drafting")
    result = apply(store.conn, D0, "T2", run_token=TOK0, agent_id="ag-abcdefgh")
    row = result.draft
    assert row is not None
    assert row.status == "failed"
    assert row.agent_id == "ag-abcdefgh"
    assert row.failure == Failure("launch_failed", None, None)


def test_t2_refuses_a_row_that_is_not_a_new_draft(store: Store) -> None:
    before = build(store, "drafting")
    update_draft(store.conn, D0, {"artifact": ArtifactRef("d" * 64, 1)})
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T2", run_token=TOK0)
    unchanged(store, before)


def test_t2_with_another_runs_token_changes_nothing(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(StateError):
        apply(store.conn, D0, "T2", run_token=TOK_OTHER)
    unchanged(store, before)


# --- T3, T4, origin ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "after"),
    [
        ("drafting", "drafting"),
        ("failed", "drafting"),
        ("abandoned", "drafting"),
        ("ready", "ready"),
    ],
)
def test_t3_sets_a_new_token_and_keeps_artifact_attempts_and_failure(
    store: Store, status: str, after: str
) -> None:
    before = build(store, status)
    row = apply(store.conn, D0, "T3", run_token=TOK_NEW).draft
    assert row is not None
    assert row.status == after
    assert row.run_token == TOK_NEW
    assert (row.artifact, row.attempts, row.failure) == (
        before.artifact,
        before.attempts,
        before.failure,
    )
    assert (row.title, row.body_md, row.generation) == (before.title, before.body_md, 0)


def test_t3_on_a_ready_draft_with_a_failure_keeps_ready_and_the_failure(store: Store) -> None:
    build(store, "ready")
    update_draft(store.conn, D0, {"failure": Failure("needs_human", "blocked")})
    row = apply(store.conn, D0, "T3", run_token=TOK_NEW).draft
    assert row is not None
    assert row.status == "ready"
    assert row.failure == Failure("needs_human", "blocked")


def test_t3_refuses_to_reuse_the_old_token(store: Store) -> None:
    before = build(store, "failed")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T3", run_token=TOK0)
    unchanged(store, before)


def test_t3_clears_the_stored_agent_only_when_asked(store: Store) -> None:
    build(store, "failed")
    update_draft(store.conn, D0, {"agent_id": "ag-abcdefgh"})
    kept = apply(store.conn, D0, "T3", run_token=TOK_NEW).draft
    assert kept is not None and kept.agent_id == "ag-abcdefgh"
    cleared = apply(store.conn, D0, "T3", run_token="9" * 32, clear_agent=True).draft
    assert cleared is not None and cleared.agent_id is None
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T3", run_token="8" * 32, clear_agent="yes")


def test_origin_goes_from_interactive_to_headless_at_t3(store: Store) -> None:
    build(store, "failed")
    row = apply(store.conn, D0, "T3", run_token=TOK_NEW, headless=True).draft
    assert row is not None
    assert row.origin == "headless"


def test_an_interactive_continuation_never_relabels_a_headless_draft(store: Store) -> None:
    build(store, "failed", origin="headless")
    row = apply(store.conn, D0, "T3", run_token=TOK_NEW, headless=False).draft
    assert row is not None
    assert row.origin == "headless"
    row = apply(
        store.conn, D0, "T5", content=content(), run_headless=False, run_token=TOK_NEW
    ).draft
    assert row is not None
    assert row.origin == "headless"
    row = apply(store.conn, D0, "T3", run_token=TOK_3, headless=False).draft
    assert row is not None
    assert row.origin == "headless"


def test_t5_of_an_adopted_headless_run_makes_the_draft_headless(store: Store) -> None:
    build(store, "drafting")
    row = apply(store.conn, D0, "T5", content=content(), run_headless=True).draft
    assert row is not None
    assert row.origin == "headless"


# --- T5 --------------------------------------------------------------------------------


def test_t5_replaces_the_content_and_stores_the_artifact_reference(store: Store) -> None:
    build(store, "drafting")
    art = content(
        type="Story",
        title="New",
        body_md="# Body\n",
        parent="PROJ-9",
        labels=("a", "b"),
        assignee="me",
        fields={"Points": 3},
        notes="n",
        sha256="e" * 64,
        size=77,
    )
    row = apply(store.conn, D0, "T5", content=art).draft
    assert row is not None
    assert row.status == "ready"
    assert (row.type, row.title, row.body_md, row.parent, row.assignee) == (
        "Story",
        "New",
        "# Body\n",
        "PROJ-9",
        "me",
    )
    assert row.ticket_labels == ("a", "b")
    assert row.fields == {"Points": 3}
    assert row.notes == "n"
    assert row.artifact == ArtifactRef("e" * 64, 77)
    assert row.warnings == ()
    assert row.failure is None
    assert row.overrides == ()


def test_t5_drops_a_differing_type_and_stores_the_warning(store: Store) -> None:
    build(store, "drafting", seed=Seed(type="Bug"))
    row = apply(store.conn, D0, "T5", content=content(type="Story")).draft
    assert row is not None
    assert row.type == "Bug"
    assert row.warnings == (drafts.DraftWarning("fixed_field_changed", "type", "Story"),)


def test_t5_drops_a_differing_or_omitted_parent(store: Store) -> None:
    build(store, "drafting", seed=Seed(parent="PROJ-1"))
    row = apply(store.conn, D0, "T5", content=content(parent="PROJ-2")).draft
    assert row is not None
    assert row.parent == "PROJ-1"
    assert row.warnings == (drafts.DraftWarning("fixed_field_changed", "parent", "PROJ-2"),)
    row = apply(store.conn, D0, "T5", content=content(parent=None)).draft
    assert row is not None
    assert row.parent == "PROJ-1"
    assert row.warnings == (drafts.DraftWarning("fixed_field_changed", "parent", None),)


def test_t5_an_omitted_fixed_label_is_added_back_and_warned(store: Store) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=("fixed",)))
    row = apply(store.conn, D0, "T5", content=content(labels=("other", "more"))).draft
    assert row is not None
    assert row.ticket_labels == ("fixed", "other", "more")
    assert row.warnings == (
        drafts.DraftWarning("fixed_field_changed", "ticket_labels", "other, more"),
    )


def test_t5_a_label_list_that_omits_the_key_warns_with_null(store: Store) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=("fixed",)))
    row = apply(store.conn, D0, "T5", content=content(labels=None)).draft
    assert row is not None
    assert row.ticket_labels == ("fixed",)
    assert row.warnings == (drafts.DraftWarning("fixed_field_changed", "ticket_labels", None),)


def test_t5_fixed_labels_present_in_the_artifact_do_not_warn_and_do_not_repeat(
    store: Store,
) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=("fixed", "two")))
    row = apply(store.conn, D0, "T5", content=content(labels=("two", "x", "fixed", "x"))).draft
    assert row is not None
    assert row.ticket_labels == ("fixed", "two", "x")
    assert row.warnings == ()


def test_t5_the_fixed_labels_always_survive_the_cap(store: Store) -> None:
    fixed = tuple(f"f{n}" for n in range(15))
    build(store, "drafting", seed=Seed(ticket_labels=fixed))
    extra = tuple(f"x{n}" for n in range(20))
    row = apply(store.conn, D0, "T5", content=content(labels=extra)).draft
    assert row is not None
    assert row.ticket_labels[:15] == fixed
    assert len(row.ticket_labels) == drafts.LABELS_MAX


def test_t5_an_empty_seed_label_list_counts_as_not_given(store: Store) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=()))
    row = apply(store.conn, D0, "T5", content=content(labels=("a",))).draft
    assert row is not None
    assert row.ticket_labels == ("a",)
    assert row.warnings == ()


def test_t5_clears_overrides_and_failure_and_replaces_the_warnings(store: Store) -> None:
    build(store, "ready", seed=Seed(type="Bug"))
    update_draft(
        store.conn,
        D0,
        {
            "overrides": ["title", "labels"],
            "failure": Failure("needs_human", "blocked"),
            "warnings": [drafts.DraftWarning("fixed_field_changed", "parent", "PROJ-5")],
        },
    )
    row = apply(store.conn, D0, "T5", content=content(type="Bug", title="Fresh")).draft
    assert row is not None
    assert row.overrides == ()
    assert row.failure is None
    assert row.warnings == ()
    assert row.title == "Fresh"
    assert row.status == "ready"


def test_t5_a_continuation_rebuilds_from_the_seed_not_from_the_last_artifact(
    store: Store,
) -> None:
    build(store, "drafting", seed=Seed(type="Bug"))
    apply(store.conn, D0, "T5", content=content(type="Story"))
    row = apply(store.conn, D0, "T5", content=content(type="Task")).draft
    assert row is not None
    assert row.type == "Bug"
    assert row.warnings == (drafts.DraftWarning("fixed_field_changed", "type", "Task"),)
    assert row.seed == Seed(type="Bug")


def test_t5_never_changes_site_project_repo_generation_or_attempts(store: Store) -> None:
    before = build(store, "ready")
    row = apply(store.conn, D0, "T5", content=content()).draft
    assert row is not None
    assert (row.site, row.project, row.repo, row.generation, row.attempts) == (
        before.site,
        before.project,
        before.repo,
        0,
        (),
    )


def test_t5_stores_hostile_text_verbatim_through_parameters(store: Store) -> None:
    build(store, "drafting")
    title = "'); DROP TABLE drafts;--"
    body = "x'; DELETE FROM attempts; -- é中\n\\"
    row = apply(store.conn, D0, "T5", content=content(title=title, body_md=body)).draft
    assert row is not None
    assert (row.title, row.body_md) == (title, body)
    assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1


def test_t5_with_a_run_token_that_is_not_the_stored_one_changes_nothing(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(StateError) as info:
        apply(store.conn, D0, "T5", content=content(), run_token=TOK_OTHER)
    assert info.value.code == "unavailable"
    unchanged(store, before)
    apply(store.conn, D0, "T5", content=content(), run_token=TOK0)


def test_t5_with_an_invalid_value_leaves_the_stored_artifact_alone(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T5", content=content(title="bad\x00title"))
    unchanged(store, before)


def test_t5_a_lone_surrogate_in_the_artifact_is_refused_and_nothing_changes(
    store: Store,
) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T5", content=content(body_md="a\ud800b"))
    unchanged(store, before)


# --- T6 --------------------------------------------------------------------------------


def test_t6_on_a_draft_with_a_stored_artifact_leaves_it_ready_with_failure_set(
    store: Store,
) -> None:
    before = build(store, "ready")
    failure = Failure("needs_human", "blocked")
    row = apply(store.conn, D0, "T6", failure=failure).draft
    assert row is not None
    assert row.status == "ready"
    assert row.failure == failure
    assert (row.artifact, row.title, row.body_md, row.type) == (
        before.artifact,
        before.title,
        before.body_md,
        before.type,
    )


def test_t6_with_a_stored_artifact_ignores_abandoned_and_stays_ready(store: Store) -> None:
    build(store, "ready")
    row = apply(
        store.conn, D0, "T6", failure=Failure("no_report", "exited-unreported"), abandoned=True
    ).draft
    assert row is not None
    assert row.status == "ready"
    assert row.failure is not None


def test_t6_without_an_artifact_is_failed_with_the_failure(store: Store) -> None:
    build(store, "drafting")
    failure = Failure("artifact_invalid", "done", "schema")
    row = apply(store.conn, D0, "T6", failure=failure, agent_id="ag-abcdefgh").draft
    assert row is not None
    assert row.status == "failed"
    assert row.failure == failure
    assert row.agent_id == "ag-abcdefgh"
    assert row.artifact is None


def test_t6_abandoned_has_no_failure_and_clears_an_old_one(store: Store) -> None:
    build(store, "failed")
    apply(store.conn, D0, "T3", run_token=TOK_NEW)
    row = apply(store.conn, D0, "T6", abandoned=True).draft
    assert row is not None
    assert row.status == "abandoned"
    assert row.failure is None


def test_t6_inputs_that_contradict_the_status_are_refused(store: Store) -> None:
    for status, kw in (
        ("drafting", {}),  # failed needs a failure
        ("drafting", {"abandoned": True, "failure": Failure("no_report", "killed")}),
        ("ready", {}),  # a stored artifact needs the failure
    ):
        store.conn.execute("DELETE FROM drafts")
        before = build(store, status)
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T6", **kw)
        unchanged(store, before)


# --- T7, T8 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("created", "already_created"),
        ("sprint_failed", "already_created"),
        ("unknown", "draft_not_ready"),
    ],
)
def test_t8_refuses_with_exit_20_and_writes_nothing(store: Store, status: str, reason: str) -> None:
    before = build(store, status)
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T8")
    assert (info.value.code, info.value.exit_code, info.value.reason) == ("refused", 20, reason)
    unchanged(store, before)


# --- T9 --------------------------------------------------------------------------------


def test_t9_saves_the_edits_and_marks_them_as_overrides(store: Store) -> None:
    build(store, "ready")
    edits: dict[str, object] = {
        "title": "Mine",
        "body_md": "Mine too",
        "ticket_labels": ["l1"],
        "assignee": "me",
        "fields": {"F": "v"},
        "sprint": Sprint(selector="next", step="none"),
    }
    row = apply(store.conn, D0, "T9", edits=edits).draft
    assert row is not None
    assert (row.status, row.generation, row.attempts) == ("ready", 0, ())
    assert (row.title, row.body_md, row.ticket_labels, row.assignee) == (
        "Mine",
        "Mine too",
        ("l1",),
        "me",
    )
    assert row.fields == {"F": "v"}
    assert row.sprint.selector == "next"
    assert set(row.overrides) == {"title", "body", "labels", "assignee", "fields", "sprint"}


def test_t9_overrides_accumulate_without_repeats(store: Store) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T9", edits={"title": "One"})
    row = apply(store.conn, D0, "T9", edits={"title": "Two", "type": "Bug"}).draft
    assert row is not None
    assert row.overrides == ("title", "type")


def test_t9_with_no_edits_writes_nothing(store: Store) -> None:
    before = build(store, "unknown")
    result = apply(store.conn, D0, "T9", edits={})
    assert not result.changed
    unchanged(store, before)


def test_t9_refuses_a_column_that_is_not_an_edit(store: Store) -> None:
    before = build(store, "ready")
    for column in ("status", "generation", "created_key", "run_token", "seed", "origin", "x"):
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T9", edits={column: "v"})
    unchanged(store, before)


def test_t9_after_an_attempt_a_different_site_or_project_is_refused(store: Store) -> None:
    for status in ("unknown", "created"):
        store.conn.execute("DELETE FROM drafts")
        before = build(store, status)
        for column, value in (("site", "other"), ("project", "OTHER")):
            with pytest.raises(Refused) as info:
                apply(store.conn, D0, "T9", edits={column: value, "title": "x"})
            assert (info.value.code, info.value.exit_code, info.value.reason) == (
                "refused",
                20,
                "attempt_recorded",
            )
            unchanged(store, before)
        # the same value is not a change
        apply(store.conn, D0, "T9", edits={"site": "main"})


def test_t9_before_any_attempt_site_and_project_can_change(store: Store) -> None:
    build(store, "ready")
    row = apply(store.conn, D0, "T9", edits={"project": "OTHER"}).draft
    assert row is not None
    assert row.project == "OTHER"
    assert row.overrides == ("project",)


def test_t9_leaves_the_generation_alone_for_a_declined_again(store: Store) -> None:
    build(store, "created")
    row = apply(store.conn, D0, "T9", edits={"title": "x"}).draft
    assert row is not None
    assert (row.generation, row.created_key, row.status) == (0, "PROJ-1", "created")


def test_t9_an_invalid_edit_changes_nothing_at_all(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T9", edits={"title": "ok", "ticket_labels": ["bad label"]})
    unchanged(store, before)


# --- T10 -------------------------------------------------------------------------------


def test_t10_from_ready_inserts_the_unknown_attempt_in_one_transaction(store: Store) -> None:
    build(store, "ready")
    result = apply(store.conn, D0, "T10", plan_sha256=SHA)
    row = result.draft
    assert row is not None
    assert row.status == "unknown"
    assert row.generation == 0
    assert len(row.attempts) == 1
    attempt = row.attempts[0]
    assert result.attempt == attempt
    assert (attempt.n, attempt.outcome, attempt.generation) == (1, "unknown", 0)
    assert attempt.key == f"ticket-create:{D0}"
    assert (attempt.site, attempt.project, attempt.plan_sha256) == ("main", "PROJ", SHA)
    assert attempt.body_sha256 == hashlib.sha256(b"Stored body").hexdigest()


def test_t10_again_adds_a_generation_clears_the_ticket_and_resets_the_sprint(
    store: Store,
) -> None:
    build(store, "sprint_failed")
    row = apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, sprint_selector="next").draft
    assert row is not None
    assert row.status == "unknown"
    assert row.generation == 1
    assert (row.created_key, row.created_url) == (None, None)
    assert row.sprint == Sprint(selector="next", step="none")
    assert [a.generation for a in row.attempts] == [0, 1]
    assert row.attempts[1].key == f"ticket-create:{D0}:1"
    assert row.attempts[0].outcome == "created"


def test_t10_again_without_a_sprint_resets_to_no_selector(store: Store) -> None:
    build(store, "created")
    row = apply(store.conn, D0, "T10", plan_sha256=SHA, again=True).draft
    assert row is not None
    assert row.sprint == Sprint()


def test_t10_again_from_unknown_starts_a_new_generation(store: Store) -> None:
    build(store, "unknown")
    row = apply(store.conn, D0, "T10", plan_sha256=SHA, again=True).draft
    assert row is not None
    assert row.generation == 1
    assert [(a.generation, a.outcome) for a in row.attempts] == [(0, "unknown"), (1, "unknown")]


def test_t10_from_unknown_without_again_keeps_the_key_and_adds_an_attempt(
    store: Store,
) -> None:
    build(store, "unknown")
    row = apply(store.conn, D0, "T10", plan_sha256=SHA).draft
    assert row is not None
    assert row.generation == 0
    assert [a.n for a in row.attempts] == [1, 2]
    assert row.attempts[0].key == row.attempts[1].key


@pytest.mark.parametrize("status", ["created", "sprint_failed"])
def test_t10_from_a_created_draft_needs_again(store: Store, status: str) -> None:
    before = build(store, status)
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T10", plan_sha256=SHA)
    assert (info.value.code, info.value.exit_code, info.value.reason) == (
        "refused",
        20,
        "already_created",
    )
    unchanged(store, before)


def test_t10_again_from_ready_is_an_invalid_combination(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    assert (info.value.code, info.value.exit_code, info.value.reason) == (
        "usage",
        2,
        "invalid_combination",
    )
    unchanged(store, before)


def test_t10_is_atomic_when_the_attempt_cannot_be_inserted(store: Store) -> None:
    build(store, "created")
    insert_row = store.conn.execute("SELECT attempt_id FROM attempts").fetchone()[0]
    before = _get(store)
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, attempt_id=insert_row)
    unchanged(store, before)


def test_t10_stores_a_caller_supplied_ticketctl_attempt_id(store: Store) -> None:
    build(store, "ready")
    row = apply(store.conn, D0, "T10", plan_sha256=SHA, ticketctl_attempt_id="tc-1").draft
    assert row is not None
    assert row.attempts[0].ticketctl_attempt_id == "tc-1"


def test_t10_refuses_a_draft_without_a_body(store: Store) -> None:
    build(store, "ready")
    # a ready draft always has a body; a row that lost it is an inconsistency, not a create
    store.conn.execute("UPDATE drafts SET body_md = NULL WHERE draft_id = ?", (D0,))
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T10", plan_sha256=SHA)
    unchanged(store, before)


# --- T11 to T14 -------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["created", "reused"])
def test_t11_resolves_the_attempt_and_sets_the_ticket(store: Store, outcome: str) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    row = apply(
        store.conn,
        D0,
        "T11",
        attempt_n=1,
        outcome=outcome,
        ticket_key="PROJ-7",
        ticket_url="https://example.test/PROJ-7",
        ticketctl_attempt_id="tc-9",
    ).draft
    assert row is not None
    assert row.status == "created"
    assert (row.created_key, row.created_url) == ("PROJ-7", "https://example.test/PROJ-7")
    attempt = row.attempts[0]
    assert (attempt.outcome, attempt.ticket_key, attempt.ticketctl_attempt_id) == (
        outcome,
        "PROJ-7",
        "tc-9",
    )
    assert row.sprint.step == "none"


def test_t11_with_a_sprint_requested_is_sprint_failed_and_pending(store: Store) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, sprint_selector="open")
    row = apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-8").draft
    assert row is not None
    assert row.status == "sprint_failed"
    assert row.sprint == Sprint(selector="open", step="pending")
    assert row.created_key == "PROJ-8"


def test_t11_needs_an_unresolved_attempt_of_the_current_generation(store: Store) -> None:
    build(store, "unknown")
    for n in (2, 0):
        before = _get(store)
        with pytest.raises(UndefinedTransition):
            apply(store.conn, D0, "T11", attempt_n=n, outcome="created", ticket_key="PROJ-7")
        unchanged(store, before)
    apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-7")


def test_t11_a_second_answer_for_the_same_attempt_changes_nothing(store: Store) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-7")
    # the row is `created` now: T11 is not defined for it
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T11", attempt_n=1, outcome="reused", ticket_key="PROJ-8")
    unchanged(store, before)


def test_t11_a_bad_key_or_outcome_changes_nothing(store: Store) -> None:
    before = build(store, "unknown")
    bad_inputs: list[dict[str, Any]] = [
        {"outcome": "failed", "ticket_key": "PROJ-7"},
        {"outcome": "created", "ticket_key": "bad key"},
        {"outcome": "created", "ticket_key": "PROJ-7", "ticket_url": "javascript:x"},
        {"outcome": "unknown", "ticket_key": "PROJ-7"},
    ]
    for kw in bad_inputs:
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T11", attempt_n=1, **kw)
        unchanged(store, before)


@pytest.mark.parametrize("tid", ["T12", "T13"])
def test_t12_and_t13_fail_the_attempt_and_fall_back_to_rest_status(store: Store, tid: str) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    row = apply(store.conn, D0, tid, attempt_n=1, ticketctl_attempt_id="tc-2").draft
    assert row is not None
    assert row.status == "ready"
    attempt = row.attempts[0]
    assert (attempt.outcome, attempt.ticket_key, attempt.ticketctl_attempt_id) == (
        "failed",
        None,
        "tc-2",
    )


@pytest.mark.parametrize("tid", ["T12", "T13"])
def test_t12_and_t13_with_another_unknown_attempt_stay_unknown(store: Store, tid: str) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    row = apply(store.conn, D0, tid, attempt_n=2).draft
    assert row is not None
    assert row.status == "unknown"
    assert [a.outcome for a in row.attempts] == ["unknown", "failed"]


def test_t13_after_a_failed_again_returns_to_created_with_no_key(store: Store) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    row = apply(store.conn, D0, "T13", attempt_n=2).draft
    assert row is not None
    # `--again` cleared the key of the old ticket; the new generation's call failed
    assert row.status == "ready"
    assert row.generation == 1


def test_t14_keeps_the_attempt_unknown_and_the_status_unknown(store: Store) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    before = _get(store)
    result = apply(store.conn, D0, "T14", attempt_n=1)
    assert not result.changed
    unchanged(store, before)
    assert before.attempts[0].outcome == "unknown"
    assert before.attempts[0].ticketctl_attempt_id is None


def test_t14_needs_an_unresolved_attempt(store: Store) -> None:
    before = build(store, "unknown")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T14", attempt_n=9)
    unchanged(store, before)


# --- T15 -------------------------------------------------------------------------------


def test_t15_resolves_every_unknown_attempt_of_the_generation_and_adds_none(
    store: Store,
) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T12", attempt_n=2)
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    result = apply(
        store.conn, D0, "T15", ticket_key="PROJ-7", ticket_url="https://example.test/PROJ-7"
    )
    row = result.draft
    assert row is not None
    assert result.resolved == 2
    assert row.status == "created"
    assert (row.created_key, row.created_url) == ("PROJ-7", "https://example.test/PROJ-7")
    assert [(a.n, a.outcome) for a in row.attempts] == [(1, "reused"), (2, "failed"), (3, "reused")]
    assert row.attempts[0].ticket_key == "PROJ-7"
    assert row.attempts[1].ticket_key is None


def test_t15_does_not_touch_unknown_attempts_of_an_earlier_generation(store: Store) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    row = apply(store.conn, D0, "T15", ticket_key="PROJ-7").draft
    assert row is not None
    assert [(a.generation, a.outcome) for a in row.attempts] == [(0, "unknown"), (1, "reused")]
    # rest_status looks at the current generation only
    assert row.status == rest_status(row) == "created"


def test_t15_from_ready_records_the_ticket_with_no_attempt(store: Store) -> None:
    build(store, "ready")
    row = apply(store.conn, D0, "T15", ticket_key="PROJ-7").draft
    assert row is not None
    assert (row.status, row.created_key, row.attempts) == ("created", "PROJ-7", ())


def test_t15_with_a_sprint_requested_sets_it_pending_and_is_sprint_failed(
    store: Store,
) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T9", edits={"sprint": Sprint(selector="open", step="none")})
    row = apply(store.conn, D0, "T15", ticket_key="PROJ-7").draft
    assert row is not None
    assert row.status == "sprint_failed"
    assert row.sprint.step == "pending"


def test_t15_under_again_resolves_the_old_generation_then_bumps(store: Store) -> None:
    build(store, "unknown")
    result = apply(store.conn, D0, "T15", ticket_key="PROJ-7", again=True, sprint_selector="next")
    assert result.resolved == 1
    row = result.draft
    assert row is not None
    assert row.generation == 1
    assert (row.created_key, row.status) == ("PROJ-7", "sprint_failed")  # the sprint is pending
    assert row.sprint == Sprint(selector="next", step="pending")
    # the attempt of the generation before the bump is the one `accept` resolves
    assert [(a.generation, a.outcome, a.ticket_key) for a in row.attempts] == [
        (0, "reused", "PROJ-7")
    ]


def test_t15_again_from_ready_is_an_invalid_combination(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(Refused):
        apply(store.conn, D0, "T15", ticket_key="PROJ-7", again=True)
    unchanged(store, before)


@pytest.mark.parametrize("status", ["created", "sprint_failed"])
def test_t15_without_again_is_refused_on_a_created_draft(store: Store, status: str) -> None:
    before = build(store, status)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T15", ticket_key="PROJ-7")
    unchanged(store, before)


def test_t15_a_bad_key_changes_nothing(store: Store) -> None:
    before = build(store, "unknown")
    for key in ("", "proj-1", "PROJ-1\n", "-PROJ-1", "PROJ-1; DROP"):
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T15", ticket_key=key)
        unchanged(store, before)


# --- T16, T17 --------------------------------------------------------------------------


def test_t16_marks_the_sprint_step_and_keeps_the_key(store: Store) -> None:
    build(store, "created")
    row = apply(store.conn, D0, "T16", step="failed", sprint_id="12", sprint_name="S1").draft
    assert row is not None
    assert row.status == "sprint_failed"
    assert row.sprint.step == "failed"
    assert (row.sprint.id, row.sprint.name) == ("12", "S1")
    assert row.created_key == "PROJ-1"
    assert len(row.attempts) == 1


def test_t16_pending_is_sprint_failed_too_and_other_steps_are_refused(store: Store) -> None:
    build(store, "created")
    row = apply(store.conn, D0, "T16", step="pending").draft
    assert row is not None
    assert row.status == "sprint_failed"
    before = _get(store)
    for step in ("done", "none", "x"):
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T16", step=step)
    unchanged(store, before)


def test_t17_a_successful_sprint_only_run_is_created_and_done(store: Store) -> None:
    build(store, "sprint_failed")
    row = apply(store.conn, D0, "T17", succeeded=True, sprint_id="12", board="B").draft
    assert row is not None
    assert row.status == "created"
    assert (row.sprint.step, row.sprint.id, row.sprint.board) == ("done", "12", "B")
    assert row.sprint.selector == "open"
    assert len(row.attempts) == 1


def test_t17_a_failed_sprint_only_run_is_sprint_failed(store: Store) -> None:
    build(store, "created")
    row = apply(store.conn, D0, "T17", succeeded=False).draft
    assert row is not None
    assert (row.status, row.sprint.step) == ("sprint_failed", "failed")


def test_t16_and_t17_refuse_a_row_with_no_ticket(store: Store) -> None:
    build(store, "created")
    store.conn.execute("UPDATE drafts SET created_key = NULL WHERE draft_id = ?", (D0,))
    before = _get(store)
    cases: list[tuple[str, dict[str, Any]]] = [
        ("T16", {"step": "failed"}),
        ("T17", {"succeeded": True}),
    ]
    for tid, kw in cases:
        with pytest.raises(UndefinedTransition):
            apply(store.conn, D0, tid, **kw)
        unchanged(store, before)


# --- T18, T19 --------------------------------------------------------------------------


@pytest.mark.parametrize("status", STATUSES)
def test_t18_deletes_the_row_and_its_attempts(store: Store, status: str) -> None:
    build(store, status)
    result = apply(store.conn, D0, "T18", live=False)
    assert result.draft is None
    assert get_draft(store.conn, D0) is None
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


def test_t18_of_a_live_draft_is_refused_with_reason_live(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T18", live=True)
    assert (info.value.code, info.value.exit_code, info.value.reason) == ("refused", 20, "live")
    unchanged(store, before)


def test_t18_a_failed_teardown_keeps_the_row(store: Store) -> None:
    before = build(store, "failed")
    result = apply(store.conn, D0, "T18", live=False, teardown_failed=True)
    assert result.refusal == "teardown_failed"
    assert not result.changed
    unchanged(store, before)


def test_t19_deletes_only_past_the_cutoff(store: Store) -> None:
    build(store, "failed")
    store.conn.execute("UPDATE drafts SET updated_at = ? WHERE draft_id = ?", (NOW, D0))
    before = _get(store)
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T19", live=False, locked=False, cutoff=NOW)
    assert (info.value.code, info.value.exit_code, info.value.reason) == (
        "refused",
        20,
        "retained",
    )
    unchanged(store, before)
    apply(store.conn, D0, "T19", live=False, locked=False, cutoff="2026-01-02T03:04:05.123457Z")
    assert get_draft(store.conn, D0) is None


def test_t19_skips_a_locked_or_live_draft_and_a_failed_teardown_keeps_the_row(
    store: Store,
) -> None:
    before = build(store, "ready")
    cutoff = FAR
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T19", live=False, locked=True, cutoff=cutoff)
    assert (info.value.code, info.value.exit_code, info.value.reason) == (
        "unavailable",
        12,
        "locked",
    )
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T19", live=True, locked=False, cutoff=cutoff)
    assert (info.value.code, info.value.exit_code, info.value.reason) == ("refused", 20, "live")
    result = apply(
        store.conn, D0, "T19", live=False, locked=False, cutoff=cutoff, teardown_failed=True
    )
    assert result.refusal == "teardown_failed"
    unchanged(store, before)


# --- whole-flow invariants -------------------------------------------------------------


def test_a_run_never_destroys_a_stored_artifact(store: Store) -> None:
    before = build(store, "ready")
    steps: list[Callable[[], Applied]] = [
        lambda: apply(store.conn, D0, "T3", run_token=TOK_A, headless=True),
        lambda: apply(store.conn, D0, "T6", failure=Failure("outcome", "timeout")),
        lambda: apply(store.conn, D0, "T3", run_token=TOK_B),
        lambda: apply(store.conn, D0, "T6", failure=Failure("no_report", "exited-unreported")),
    ]
    for step in steps:
        row = step().draft
        assert row is not None
        assert row.status == "ready"
        assert row.artifact == before.artifact
        assert (row.title, row.body_md, row.type) == (before.title, before.body_md, before.type)


def test_a_full_create_flow_walks_the_table(store: Store) -> None:
    apply(store.conn, D0, "T1", origin="interactive", site="main", project="PROJ", run_token=TOK1)
    apply(store.conn, D0, "T5", content=content(), run_token=TOK1)
    apply(store.conn, D0, "T9", edits={"title": "Edited"})
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T14", attempt_n=1)
    assert _get(store).status == "unknown"
    apply(store.conn, D0, "T15", ticket_key="PROJ-5")
    row = _get(store)
    assert (row.status, row.created_key, row.title) == ("created", "PROJ-5", "Edited")
    apply(store.conn, D0, "T18", live=False)
    assert get_draft(store.conn, D0) is None


# --- R1, R2: T11 and T15 agree with rest_status --------------------------------------------


def test_t11_also_resolves_the_other_unknown_attempts_of_the_generation(store: Store) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T14", attempt_n=1)
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    row = apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-7").draft
    assert row is not None
    assert [(a.n, a.outcome, a.ticket_key) for a in row.attempts] == [
        (1, "reused", "PROJ-7"),
        (2, "created", "PROJ-7"),
    ]
    assert row.status == rest_status(row) == "created"


def test_t11_leaves_the_unknown_attempts_of_an_earlier_generation_alone(store: Store) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    row = apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-7").draft
    assert row is not None
    assert [(a.generation, a.outcome) for a in row.attempts] == [(0, "unknown"), (1, "created")]
    assert row.status == rest_status(row) == "created"


def test_t11_on_an_attempt_that_is_not_the_unresolved_current_one_stays_refused(
    store: Store,
) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T12", attempt_n=1)  # attempt 1 is resolved, attempt 2 is unknown
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-7")
    unchanged(store, before)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T14", attempt_n=1)
    unchanged(store, before)
    apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-7")


def test_t11_an_attempt_of_an_older_generation_is_refused(store: Store) -> None:
    build(store, "unknown")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-7")
    unchanged(store, before)


@pytest.mark.parametrize("tid", ["T11", "T12"])
def test_a_resolve_that_matches_no_row_is_a_lost_race_and_changes_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, tid: str
) -> None:
    before = build(store, "unknown")
    monkeypatch.setattr(drafts, "resolve_attempt", lambda *a, **k: False)
    kw: dict[str, Any] = {"attempt_n": 1}
    if tid == "T11":
        kw |= {"outcome": "created", "ticket_key": "PROJ-7"}
    with pytest.raises(LostRace):
        apply(store.conn, D0, tid, **kw)
    unchanged(store, before)


# --- R3: T2 only deletes the row T1 just wrote ---------------------------------------------


def test_t2_never_deletes_a_continued_draft(store: Store) -> None:
    apply(store.conn, D0, "T1", origin="interactive", site="main", project="PROJ", run_token=TOK0)
    apply(store.conn, D0, "T6", abandoned=True, agent_id="ag-abcdefgh")
    apply(store.conn, D0, "T3", run_token=TOK_NEW)
    before = _get(store)
    assert before.status == "drafting"
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T2", run_token=TOK_NEW)
    unchanged(store, before)


@pytest.mark.parametrize(
    "touch",
    [
        "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
        "plan_sha256, body_sha256, outcome, started_at) VALUES "
        f"('{D0}', 1, 0, 'main', 'PROJ', 'aaaaaaaaaaaaaaaaaaaaaa', 'k', '{SHA}', '{SHA}', "
        "'unknown', '2026-01-02T03:04:05.123456Z')",
        'UPDATE drafts SET failure = \'{"code":"launch_failed","outcome":null,"detail":null}\'',
        "UPDATE drafts SET agent_id = 'ag-abcdefgh'",
        "UPDATE drafts SET artifact_sha256 = '" + "d" * 64 + "', artifact_size = 1",
        "UPDATE drafts SET updated_at = '2026-01-02T03:04:06.000000Z'",
    ],
    ids=["attempts", "failure", "agent_id", "artifact", "updated_at"],
)
def test_t2_refuses_a_row_touched_in_any_one_way(store: Store, touch: str) -> None:
    build(store, "drafting")
    store.conn.execute(touch)
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T2", run_token=TOK0)
    unchanged(store, before)


# --- R4: the lease seam is explicit --------------------------------------------------------


def test_apply_has_no_default_lease_check(store: Store) -> None:
    before = build(store, "failed")
    with pytest.raises(TypeError):
        transitions.apply(store.conn, D0, "T3", run_token=TOK_NEW)  # type: ignore[call-arg]
    unchanged(store, before)


@pytest.mark.parametrize("bad", [None, 0, "lease"])
def test_a_lease_check_that_is_not_callable_is_refused(store: Store, bad: Any) -> None:
    before = build(store, "failed")
    with pytest.raises(ValueError):
        transitions.apply(store.conn, D0, "T3", check_lease=bad, run_token=TOK_NEW)
    unchanged(store, before)


def test_no_lease_is_a_deliberate_no_op(store: Store) -> None:
    assert NO_LEASE(store.conn) is None


class _LeaseLost(Exception):
    pass


def _adapter(
    tokens: dict[str, str], draft_id: str, mine: str
) -> Callable[[sqlite3.Connection], None]:
    """The shape of the lease seam: a closure over ``token_matches(conn, draft_id, token)``."""

    def token_matches(conn: sqlite3.Connection, did: str, token: str) -> bool:
        assert conn.in_transaction
        return tokens.get(did) == token

    def check(conn: sqlite3.Connection) -> None:
        if not token_matches(conn, draft_id, mine):
            raise _LeaseLost

    return check


def test_a_token_matches_adapter_lets_the_holder_through_and_stops_a_foreign_token(
    store: Store,
) -> None:
    before = build(store, "failed")
    tokens = {D0: "mine"}
    with pytest.raises(_LeaseLost):
        apply(store.conn, D0, "T3", check_lease=_adapter(tokens, D0, "stale"), run_token=TOK_NEW)
    unchanged(store, before)
    apply(store.conn, D0, "T3", check_lease=_adapter(tokens, D0, "mine"), run_token=TOK_NEW)
    assert _get(store).run_token == TOK_NEW


def test_the_lease_check_runs_before_the_row_is_read(store: Store) -> None:
    def foreign(conn: sqlite3.Connection) -> None:
        raise _LeaseLost

    with pytest.raises(_LeaseLost):
        apply(store.conn, D1, "T3", check_lease=foreign, run_token=TOK_NEW)  # no such draft
    with pytest.raises(NoSuchDraft):
        apply(store.conn, D1, "T3", run_token=TOK_NEW)


# --- R5: the project's error codes ---------------------------------------------------------


def test_every_error_carries_a_project_code_its_exit_code_and_a_known_reason(
    store: Store,
) -> None:
    errors: list[transitions.TransitionError] = [
        UndefinedTransition("x"),
        NoSuchDraft(),
        LostRace("x"),
        Refused("refused", "live", "x"),
        Refused("usage", "invalid_combination", "x"),
        Refused("unavailable", "locked", "x"),
        Refused("refused", "retained", "x"),
    ]
    for err in errors:
        assert err.code in EXIT_CODES
        assert err.exit_code == EXIT_CODES[err.code]
        assert err.reason is None or err.reason in REASONS[err.code]
    assert (LostRace("x").code, LostRace("x").reason) == ("unavailable", "locked")


def test_a_refusal_with_a_code_or_reason_the_project_does_not_have_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        Refused("nope", "live", "x")
    with pytest.raises(ValueError):
        Refused("refused", "nope", "x")
    with pytest.raises(ValueError):
        Refused("usage", "live", "x")


# --- R7: T18 and T19 inputs are validated -------------------------------------------------


@pytest.mark.parametrize("bad", [None, 0, 1, "yes", ()])
@pytest.mark.parametrize("name", ["live", "teardown_failed"])
def test_t18_flags_must_be_booleans(store: Store, name: str, bad: Any) -> None:
    before = build(store, "ready")
    kw: dict[str, Any] = {"live": False, name: bad}
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T18", **kw)
    unchanged(store, before)


@pytest.mark.parametrize("bad", [None, 0, 1, "yes", ()])
@pytest.mark.parametrize("name", ["live", "locked", "teardown_failed"])
def test_t19_flags_must_be_booleans(store: Store, name: str, bad: Any) -> None:
    before = build(store, "ready")
    kw: dict[str, Any] = {"live": False, "locked": False, "cutoff": FAR, name: bad}
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T19", **kw)
    unchanged(store, before)


@pytest.mark.parametrize(
    "cutoff",
    [
        None,
        0,
        "",
        "9999",
        "Z",
        "9999-01-01T00:00:00Z",
        "9999-01-01T00:00:00.000000+00:00",
        "9999-01-01T00:00:00.000000Z\n",
        "9999-01-01T00:00:00.000000z",
        "2026-13-01T00:00:00.000000Z",
        "2026-02-30T00:00:00.000000Z",
        "2026-01-01T25:00:00.000000Z",
    ],
)
def test_t19_cutoff_must_be_a_timestamp_of_the_ts_grammar(store: Store, cutoff: Any) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T19", live=False, locked=False, cutoff=cutoff)
    unchanged(store, before)


def test_t19_a_valid_cutoff_still_deletes(store: Store) -> None:
    build(store, "ready")
    assert datetime.strptime(FAR, "%Y-%m-%dT%H:%M:%S.%fZ")
    apply(store.conn, D0, "T19", live=False, locked=False, cutoff=FAR)
    assert get_draft(store.conn, D0) is None


# --- R8: expect_status and expect_generation -----------------------------------------------


def test_expect_status_and_generation_must_match_the_row(store: Store) -> None:
    before = build(store, "unknown")
    for kw in ({"expect_status": "ready"}, {"expect_generation": 1}):
        with pytest.raises(LostRace) as info:
            apply(store.conn, D0, "T14", attempt_n=1, **kw)
        assert (info.value.code, info.value.exit_code) == ("unavailable", 12)
        unchanged(store, before)
    apply(store.conn, D0, "T14", attempt_n=1, expect_status="unknown", expect_generation=0)


def test_a_transition_no_longer_defined_after_a_concurrent_move_is_a_lost_race(
    store: Store,
) -> None:
    build(store, "created")  # the row moved on from `unknown` while the caller held its answer
    before = _get(store)
    kw: dict[str, Any] = {"attempt_n": 1, "outcome": "created", "ticket_key": "PROJ-7"}
    with pytest.raises(LostRace):
        apply(store.conn, D0, "T11", expect_status="unknown", **kw)
    unchanged(store, before)
    with pytest.raises(UndefinedTransition):  # a caller that observed `created` made a mistake
        apply(store.conn, D0, "T11", expect_status="created", **kw)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T11", **kw)


@pytest.mark.parametrize(
    "kw", [{"expect_status": "nope"}, {"expect_status": 5}, {"expect_generation": "0"}]
)
def test_a_bad_expectation_is_refused(store: Store, kw: dict[str, Any]) -> None:
    before = build(store, "unknown")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T14", attempt_n=1, **kw)
    unchanged(store, before)


def _race(
    env: dict[str, str],
    store: Store,
    tid: str,
    status: str,
    inputs: dict[str, Any],
    expect_status: str,
    rounds: int = 20,
) -> list[str]:
    """Two connections apply the same transition to the same draft at the same moment."""
    ids = [f"{i:032x}" for i in range(1, rounds + 1)]
    for draft_id in ids:
        build(store, status, draft_id)
    barrier = threading.Barrier(2, timeout=20)
    results: list[list[Any]] = [[], []]

    def worker(k: int) -> None:
        try:
            with open_store(env) as mine:
                for draft_id in ids:
                    barrier.wait()
                    try:
                        transitions.apply(
                            mine.conn,
                            draft_id,
                            tid,
                            check_lease=NO_LEASE,
                            expect_status=expect_status,
                            expect_generation=0,
                            **inputs,
                        )
                        results[k].append("won")
                    except LostRace:
                        results[k].append("lost")
        except BaseException as exc:  # noqa: BLE001 - reported below
            results[k].append(exc)
            barrier.abort()

    threads = [threading.Thread(target=worker, args=(k,), daemon=True) for k in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=90)
    assert not any(t.is_alive() for t in threads)
    for r in results:
        assert all(isinstance(x, str) for x in r), r
        assert len(r) == rounds
    for i in range(rounds):
        assert sorted(r[i] for r in results) == ["lost", "won"]
    return ids


def test_two_t11_of_one_attempt_have_one_winner(env: dict[str, str], store: Store) -> None:
    inputs = {"attempt_n": 1, "outcome": "created", "ticket_key": "PROJ-7"}
    ids = _race(env, store, "T11", "unknown", inputs, "unknown")
    for draft_id in ids:
        row = get_draft(store.conn, draft_id)
        assert row is not None
        assert (row.status, row.created_key) == ("created", "PROJ-7")
        assert [a.outcome for a in row.attempts] == ["created"]


def test_two_t10_of_one_draft_have_one_winner_and_one_attempt(
    env: dict[str, str], store: Store
) -> None:
    ids = _race(env, store, "T10", "ready", {"plan_sha256": SHA}, "ready")
    for draft_id in ids:
        row = get_draft(store.conn, draft_id)
        assert row is not None
        assert (row.status, len(row.attempts)) == ("unknown", 1)


# --- R9: sqlite errors never escape raw ------------------------------------------------------


class _BeginFails:
    """A connection whose ``BEGIN IMMEDIATE`` fails with ``error``."""

    def __init__(self, conn: sqlite3.Connection, error: sqlite3.Error) -> None:
        self._conn = conn
        self._error = error

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql: str, *args: Any) -> Any:
        if sql == "BEGIN IMMEDIATE":
            raise self._error
        return self._conn.execute(sql, *args)


def test_a_busy_database_is_unavailable(store: Store) -> None:
    conn: Any = _BeginFails(store.conn, sqlite3.OperationalError("database is locked"))
    with pytest.raises(StateError) as info:
        transitions.apply(conn, D0, "T3", check_lease=NO_LEASE, run_token=TOK_NEW)
    assert (info.value.code, info.value.exit_code) == ("unavailable", 12)


def test_another_failure_to_begin_is_an_internal_error(store: Store) -> None:
    conn: Any = _BeginFails(store.conn, sqlite3.OperationalError("disk I/O error"))
    with pytest.raises(StateError) as info:
        transitions.apply(conn, D0, "T3", check_lease=NO_LEASE, run_token=TOK_NEW)
    assert (info.value.code, info.value.exit_code) == ("internal", 1)


def test_a_sqlite_error_mid_transition_rolls_back_and_is_an_internal_error(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = build(store, "failed")

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise sqlite3.IntegrityError("trigger said no")

    monkeypatch.setattr(drafts, "update_draft", boom)
    with pytest.raises(StateError) as info:
        apply(store.conn, D0, "T3", run_token=TOK_NEW)
    assert (info.value.code, info.value.exit_code) == ("internal", 1)
    assert "trigger said no" not in info.value.message
    monkeypatch.undo()
    unchanged(store, before)


def test_a_trigger_that_refuses_the_row_update_leaves_the_attempt_unknown(store: Store) -> None:
    before = build(store, "unknown")
    store.conn.execute(
        "CREATE TRIGGER refuse_key BEFORE UPDATE ON drafts WHEN NEW.created_key IS NOT NULL "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    with pytest.raises(StateError) as info:
        apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-7")
    assert (info.value.code, info.value.exit_code) == ("internal", 1)
    unchanged(store, before)
    assert [a.outcome for a in _get(store).attempts] == ["unknown"]


def test_a_failure_between_the_row_update_and_the_attempt_insert_rolls_back_both(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = build(store, "created")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected")

    monkeypatch.setattr(drafts, "insert_attempt", boom)
    with pytest.raises(RuntimeError):
        apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    monkeypatch.undo()
    unchanged(store, before)


@pytest.mark.parametrize("bad", [None, 5, "", "x", D0.upper(), D0[:-1], D0 + "0", "\ud800" * 32])
def test_a_bad_draft_id_is_a_value_error_and_nothing_is_open(store: Store, bad: Any) -> None:
    with pytest.raises(ValueError):
        apply(store.conn, bad, "T3", run_token=TOK_NEW)
    assert not store.conn.in_transaction


@pytest.mark.parametrize("seed", [{"type": "Bug"}, "Bug", 5])
def test_t1_takes_a_seed_object_only(store: Store, seed: Any) -> None:
    with pytest.raises(ValueError):
        apply(
            store.conn,
            D0,
            "T1",
            origin="interactive",
            site="main",
            project="PROJ",
            run_token=TOK1,
            seed=seed,
        )
    assert get_draft(store.conn, D0) is None


# --- R10: flags are booleans ---------------------------------------------------------------

_FLAG_CASES: list[tuple[str, str, dict[str, Any]]] = [
    ("T3", "failed", {"run_token": TOK_NEW, "headless": 1}),
    ("T5", "drafting", {"content": content(), "run_headless": "yes"}),
    ("T6", "drafting", {"abandoned": 1}),
    ("T6", "drafting", {"failure": Failure("outcome", "killed"), "abandoned": None}),
    ("T9", "ready", {"edits": {"title": "x"}, "again": 1}),
    ("T10", "created", {"plan_sha256": SHA, "again": 1}),
    ("T10", "ready", {"plan_sha256": SHA, "again": 1}),
    ("T15", "unknown", {"ticket_key": "PROJ-7", "again": "yes"}),
    ("T17", "created", {"succeeded": 1}),
]


@pytest.mark.parametrize(("tid", "status", "kw"), _FLAG_CASES)
def test_a_flag_that_is_not_a_boolean_is_refused(
    store: Store, tid: str, status: str, kw: dict[str, Any]
) -> None:
    before = build(store, status)
    with pytest.raises(ValueError):
        apply(store.conn, D0, tid, **kw)
    unchanged(store, before)


# --- R11: run tokens -----------------------------------------------------------------------

_BAD_TOKENS = [None, 5, "", "tok", "A0" * 16, "a0" * 15, "a0" * 17, "g0" * 16, "a0" * 16 + "\n"]


@pytest.mark.parametrize("bad", _BAD_TOKENS)
def test_t1_needs_a_well_formed_run_token(store: Store, bad: Any) -> None:
    with pytest.raises(ValueError):
        apply(
            store.conn, D0, "T1", origin="interactive", site="main", project="PROJ", run_token=bad
        )
    assert get_draft(store.conn, D0) is None


@pytest.mark.parametrize(
    ("tid", "status", "kw"),
    [
        ("T2", "drafting", {}),
        ("T3", "failed", {}),
        ("T5", "drafting", {"content": content()}),
    ],
)
@pytest.mark.parametrize("bad", _BAD_TOKENS)
def test_the_other_transitions_need_a_well_formed_run_token(
    store: Store, tid: str, status: str, kw: dict[str, Any], bad: Any
) -> None:
    before = build(store, status)
    with pytest.raises(ValueError):
        apply(store.conn, D0, tid, run_token=bad, **kw)
    unchanged(store, before)


@pytest.mark.parametrize("bad", [x for x in _BAD_TOKENS if x is not None])
def test_t6_validates_a_run_token_when_one_is_given(store: Store, bad: Any) -> None:
    before = build(store, "drafting")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T6", failure=Failure("outcome", "killed"), run_token=bad)
    unchanged(store, before)


def test_t5_and_t6_with_another_runs_token_are_a_lost_race(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(LostRace):
        apply(store.conn, D0, "T5", content=content(), run_token=TOK_OTHER)
    with pytest.raises(LostRace):
        apply(store.conn, D0, "T6", failure=Failure("outcome", "killed"), run_token=TOK_OTHER)
    unchanged(store, before)
    row = apply(store.conn, D0, "T6", failure=Failure("outcome", "killed"), run_token=TOK0).draft
    assert row is not None
    assert row.status == "failed"


def test_t5_has_no_default_run_token(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(TypeError):
        transitions.apply(store.conn, D0, "T5", check_lease=NO_LEASE, content=content())
    unchanged(store, before)


# --- R12: T1 cannot create a draft that T5 can never fill -----------------------------------


@pytest.mark.parametrize("bad", ["x\x00", "x" * 500, "", " x", "x\ud800"])
def test_t1_checks_the_seed_type_against_the_type_grammar(store: Store, bad: str) -> None:
    with pytest.raises(ValueError):
        apply(
            store.conn,
            D0,
            "T1",
            origin="interactive",
            site="main",
            project="PROJ",
            run_token=TOK1,
            seed=Seed(type=bad),
        )
    assert get_draft(store.conn, D0) is None


def test_t1_checks_the_seed_parent_and_labels(store: Store) -> None:
    for seed in (Seed(parent="bad"), Seed(ticket_labels=("bad label",))):
        with pytest.raises(ValueError):
            apply(
                store.conn,
                D0,
                "T1",
                origin="interactive",
                site="main",
                project="PROJ",
                run_token=TOK1,
                seed=seed,
            )
    assert get_draft(store.conn, D0) is None


# --- R13: T9 --again and the freeze ---------------------------------------------------------


def test_t9_again_lifts_the_attempt_freeze_for_the_new_generation(store: Store) -> None:
    build(store, "created")
    with pytest.raises(Refused):
        apply(store.conn, D0, "T9", edits={"site": "other"})
    row = apply(store.conn, D0, "T9", edits={"site": "other", "project": "OTHER"}, again=True).draft
    assert row is not None
    assert (row.site, row.project) == ("other", "OTHER")
    assert (row.generation, row.created_key) == (0, "PROJ-1")  # T10 makes the generation


def test_t9_freezes_site_and_project_once_a_ticket_is_accepted(store: Store) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T15", ticket_key="PROJ-7")  # accept on ready: a key, no attempt row
    before = _get(store)
    assert before.attempts == ()
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T9", edits={"site": "other"})
    assert info.value.reason == "attempt_recorded"
    unchanged(store, before)
    apply(store.conn, D0, "T9", edits={"site": "other"}, again=True)


def test_t9_an_attempt_of_an_older_generation_or_a_failed_one_does_not_freeze(
    store: Store,
) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    apply(store.conn, D0, "T13", attempt_n=2)  # generation 1 failed; generation 0 created
    assert _get(store).created_key is None
    row = apply(store.conn, D0, "T9", edits={"site": "other"}).draft
    assert row is not None
    assert row.site == "other"


@pytest.mark.parametrize(
    "sprint",
    [
        Sprint(selector="open", id="5"),
        Sprint(selector="open", name="S"),
        Sprint(selector="open", step="pending"),
        Sprint(selector="open", step="done"),
        "open",
        None,
    ],
)
def test_t9_a_sprint_edit_is_a_selector_only(store: Store, sprint: Any) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T9", edits={"sprint": sprint})
    unchanged(store, before)


@pytest.mark.parametrize("step", ["pending", "failed"])
def test_t9_refuses_a_sprint_edit_once_the_sprint_step_has_started(store: Store, step: str) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, sprint_selector="open")
    apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-8")
    if step == "failed":
        apply(store.conn, D0, "T16", step="failed")
    before = _get(store)
    assert before.status == "sprint_failed"
    with pytest.raises(Refused):
        apply(store.conn, D0, "T9", edits={"sprint": Sprint(selector="next", board="B")})
    assert _get(store) == before


@pytest.mark.parametrize("step", ["pending", "failed"])
def test_t9_again_lifts_the_sprint_freeze_and_leaves_the_stored_sprint_for_t10(
    store: Store, step: str
) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, sprint_selector="open")
    apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-8")
    if step == "failed":
        apply(store.conn, D0, "T16", step="failed")
    before = _get(store)
    assert before.status == "sprint_failed"
    # Saving the new selector here would leave a created ticket whose sprint step is `none`
    # under the status `sprint_failed`; T10 resets the sprint to the call's selector instead.
    result = apply(
        store.conn, D0, "T9", edits={"sprint": Sprint(selector="next", board="B")}, again=True
    )
    assert not result.changed
    assert _get(store) == before


def test_t9_again_still_saves_the_other_edits_beside_a_frozen_sprint(store: Store) -> None:
    build(store, "created")
    apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, sprint_selector="open")
    apply(store.conn, D0, "T11", attempt_n=2, outcome="created", ticket_key="PROJ-8")
    row = apply(
        store.conn,
        D0,
        "T9",
        edits={"sprint": Sprint(selector="next"), "title": "Mine"},
        again=True,
    ).draft
    assert row is not None
    assert row.title == "Mine" and row.overrides == ("title",)
    assert row.sprint == Sprint(selector="open", step="pending")


def test_t9_a_sprint_edit_keeps_the_stored_board_when_the_call_gives_none(
    store: Store,
) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T9", edits={"sprint": Sprint(selector="next", board="B")})
    row = apply(store.conn, D0, "T9", edits={"sprint": Sprint(selector="open")}).draft
    assert row is not None
    assert row.sprint == Sprint(selector="open", board="B")


def test_t9_a_selector_with_a_board_is_a_valid_sprint_edit(store: Store) -> None:
    build(store, "ready")
    row = apply(store.conn, D0, "T9", edits={"sprint": Sprint(selector="next", board="B")}).draft
    assert row is not None
    assert row.sprint == Sprint(selector="next", board="B")


@pytest.mark.parametrize(("tid", "status"), [("T10", "created"), ("T15", "ready")])
def test_a_sprint_selector_needs_again(store: Store, tid: str, status: str) -> None:
    before = build(store, status)
    kw: dict[str, Any] = {"plan_sha256": SHA} if tid == "T10" else {"ticket_key": "PROJ-7"}
    with pytest.raises(ValueError):
        apply(store.conn, D0, tid, sprint_selector="open", **kw)
    unchanged(store, before)


# --- R14: shapes ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "art",
    [
        "not content",
        None,
        content(title=5),
        content(title=""),
        content(labels="abc"),
        content(labels=5),
        content(labels=("a", 5)),
        content(notes=5),
        content(fields="abc"),
        content(fields=5),
        content(fields={1: "x"}),
        content(fields=[("a", "b")]),
        content(parent=5),
        content(assignee=5),
        content(body_md=None),
    ],
    ids=lambda a: repr(a)[:40],
)
def test_t5_checks_the_shape_of_the_artifact_content(store: Store, art: Any) -> None:
    before = build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T5", content=art)
    unchanged(store, before)


def test_t10_refuses_an_empty_body_as_it_refuses_none(store: Store) -> None:
    build(store, "ready")
    store.conn.execute("UPDATE drafts SET body_md = '' WHERE draft_id = ?", (D0,))
    before = _get(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T10", plan_sha256=SHA)
    unchanged(store, before)


@pytest.mark.parametrize("tid", ["T16", "T17"])
@pytest.mark.parametrize(
    "kw", [{"sprint_name": 5}, {"sprint_name": "a\ud800"}, {"board": 5}, {"sprint_id": "x"}]
)
def test_the_sprint_steps_check_the_text_they_store(
    store: Store, tid: str, kw: dict[str, Any]
) -> None:
    before = build(store, "created")
    base: dict[str, Any] = {"step": "failed"} if tid == "T16" else {"succeeded": True}
    with pytest.raises(ValueError):
        apply(store.conn, D0, tid, **base, **kw)
    unchanged(store, before)


def test_a_later_sprint_step_keeps_what_an_earlier_one_stored(store: Store) -> None:
    build(store, "sprint_failed")
    apply(store.conn, D0, "T16", step="pending", sprint_id="12", sprint_name="S", board="B")
    row = apply(store.conn, D0, "T17", succeeded=True, sprint_name="S2").draft
    assert row is not None
    assert (row.sprint.id, row.sprint.name, row.sprint.board) == ("12", "S2", "B")
    row = apply(store.conn, D0, "T16", step="failed", board="C").draft
    assert row is not None
    assert (row.sprint.id, row.sprint.name, row.sprint.board) == ("12", "S2", "C")


# --- R15: a stored ticketctl_attempt_id is never replaced ------------------------------------


@pytest.mark.parametrize("tid", ["T11", "T12", "T13"])
def test_an_attempt_keeps_its_ticketctl_attempt_id(store: Store, tid: str) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T10", plan_sha256=SHA, ticketctl_attempt_id="tc-1")
    before = _get(store)
    kw: dict[str, Any] = {"attempt_n": 1, "ticketctl_attempt_id": "tc-2"}
    if tid == "T11":
        kw |= {"outcome": "created", "ticket_key": "PROJ-7"}
    with pytest.raises(ValueError):
        apply(store.conn, D0, tid, **kw)
    unchanged(store, before)
    kw["ticketctl_attempt_id"] = "tc-1"  # the same value is no overwrite
    row = apply(store.conn, D0, tid, **kw).draft
    assert row is not None
    assert row.attempts[0].ticketctl_attempt_id == "tc-1"


# --- R16: labels --------------------------------------------------------------------------


def test_t5_a_fixed_label_listed_twice_is_stored_once(store: Store) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=("fixed", "fixed", "two")))
    row = apply(store.conn, D0, "T5", content=content(labels=("two", "x"))).draft
    assert row is not None
    assert row.ticket_labels == ("fixed", "two", "x")


def test_t5_labels_over_the_cap_are_dropped_from_the_end(store: Store) -> None:
    build(store, "drafting", seed=Seed(ticket_labels=("fixed",)))
    extra = tuple(f"x{n}" for n in range(30))
    row = apply(store.conn, D0, "T5", content=content(labels=extra)).draft
    assert row is not None
    assert row.ticket_labels == ("fixed", *extra[: drafts.LABELS_MAX - 1])


# --- Q3: guards and rollbacks ------------------------------------------------------------------


def test_write_is_conditional_on_the_status_and_generation_just_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(store, "failed")
    seen: list[Any] = []
    real = drafts.update_draft

    def spy(conn: Any, draft_id: Any, changes: Any, **kw: Any) -> bool:
        seen.append(kw.get("expect"))
        return real(conn, draft_id, changes, **kw)

    monkeypatch.setattr(drafts, "update_draft", spy)
    apply(store.conn, D0, "T3", run_token=TOK_NEW)
    assert seen == [{"status": "failed", "generation": 0}]


def test_a_conditional_write_that_matches_no_row_is_a_lost_race(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = build(store, "failed")
    monkeypatch.setattr(drafts, "update_draft", lambda *a, **k: False)
    with pytest.raises(LostRace):
        apply(store.conn, D0, "T3", run_token=TOK_NEW)
    monkeypatch.undo()
    unchanged(store, before)


# --- R17, R18: the seams are marked ----------------------------------------------------------

_SOURCE = Path(transitions.__file__).read_text(encoding="utf-8")


def test_the_module_names_the_lease_seam() -> None:
    doc = transitions.__doc__ or ""
    for word in ("lease", "NO_LEASE", "#37", "token_matches", "check_token", "nested"):
        assert word in doc, word
    assert "TODO(#12)" not in _SOURCE  # the gate (#12) passes the closure and the cleanup is done


def test_every_delete_of_a_row_goes_through_the_one_helper_that_deletes_the_lease_row() -> None:
    lines = _SOURCE.splitlines()
    calls = [i for i, line in enumerate(lines) if "drafts.delete_draft(" in line]
    assert len(calls) == 1
    assert "DELETE FROM lease" in lines[calls[0] + 1]
    assert _SOURCE.count("_delete_row(ctx)") == 2  # T2, and the shared delete of T18 and T19


def test_artifact_content_names_who_builds_it() -> None:
    doc = ArtifactContent.__doc__ or ""
    assert "outcomes.read_content" in doc
    assert "TODO(#26)" not in _SOURCE  # resolved: outcomes.py builds the content
