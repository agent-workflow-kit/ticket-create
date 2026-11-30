"""The draft state machine T1 to T19 (docs/interface.md, Transitions).

The table-driven part is generated from the interface text: every row of the Transitions
table becomes one case per allowed source status, and every (status, transition) pair the
table does not allow becomes a negative case. A drift test pins the module's data table to
the interface, so editing either side alone fails.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts, transitions
from ticket_create.drafts import (
    ArtifactRef,
    Draft,
    Failure,
    Seed,
    Sprint,
    get_draft,
    insert_attempt,
    insert_draft,
    resolve_attempt,
    rest_status,
    update_draft,
)
from ticket_create.state import StateError, Store, open_store
from ticket_create.transitions import (
    TABLE,
    Applied,
    ArtifactContent,
    NoSuchDraft,
    Refused,
    UndefinedTransition,
    apply,
)

ROOT = Path(__file__).parent.parent
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")

D0 = "0123456789abcdef0123456789abcdef"
D1 = "fedcba9876543210fedcba9876543210"
NOW = "2026-01-02T03:04:05.123456Z"
SHA = "a" * 64
STATUSES = sorted(drafts.STATUSES)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    with open_store(env) as s:
        yield s


# --- the interface table, parsed ---------------------------------------------------


@dataclass(frozen=True)
class DocRow:
    id: str
    sources: frozenset[str] | None  # None: "none" (no row yet)
    targets: frozenset[str]
    event: str


def _tokens(cell: str) -> set[str]:
    return set(re.findall(r"`([a-z_]+)`", cell))


def parse_table() -> dict[str, DocRow]:
    rows: dict[str, DocRow] = {}
    for line in INTERFACE.splitlines():
        match = re.fullmatch(r"\| (T[0-9]+) \|(.*)\|", line)
        if match is None:
            continue
        cells = [c.strip() for c in match.group(2).split("|")]
        assert len(cells) == 4, line
        src, event, dst, _notes = cells
        sources: frozenset[str] | None
        if src == "none":
            sources = None
        elif src.startswith("the states of T3"):
            sources = rows["T3"].sources
        elif src.startswith("any status"):
            sources = frozenset(drafts.STATUSES)
        else:
            sources = frozenset(_tokens(src) & drafts.STATUSES)
        targets = _tokens(dst) & (drafts.STATUSES | {"rest_status"})
        if dst.startswith("unchanged"):
            targets.add("unchanged")
        if dst.startswith(("none", "row deleted")):
            targets.add("deleted")
        rows[match.group(1)] = DocRow(match.group(1), sources, frozenset(targets), event)
    return rows


DOC = parse_table()


def test_the_interface_table_has_the_rows_t1_to_t19_in_order() -> None:
    assert list(DOC) == [f"T{n}" for n in range(1, 20)]
    for row in DOC.values():
        assert row.targets, row.id
        assert row.sources is None or row.sources, row.id


def test_the_data_table_matches_the_interface_table() -> None:
    assert list(TABLE) == list(DOC)
    for tid, doc in DOC.items():
        spec = TABLE[tid]
        assert spec.targets == doc.targets, tid
        if doc.sources is None:
            # T1 has no row yet; T2 acts on the row T1 just wrote (a new draft's `drafting` row).
            assert spec.sources == {"T1": frozenset(), "T2": frozenset({"drafting"})}[tid], tid
        else:
            assert spec.sources == doc.sources, tid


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
    run_token: str = "tok-0",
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
    elif status in ("created", "sprint_failed"):
        insert_attempt(conn, draft_id, plan_sha256=SHA, body_sha256="b" * 64, now=NOW)
        resolve_attempt(conn, draft_id, 1, "created", ticket_key="PROJ-1")
        changes: dict[str, object] = {
            "status": status,
            "created_key": "PROJ-1",
            "created_url": "https://example.test/PROJ-1",
        }
        if status == "sprint_failed":
            changes["sprint"] = Sprint(selector="open", step="pending")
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
        "T1": {"origin": "interactive", "site": "main", "project": "PROJ", "run_token": "tok-1"},
        "T2": {"run_token": "tok-0"},
        "T3": {"run_token": "tok-new"},
        "T4": {},
        "T5": {"content": content()},
        "T6": {"failure": Failure("outcome", "killed")},
        "T7": {},
        "T8": {},
        "T9": {"edits": {"title": "Edited title"}},
        "T10": {"plan_sha256": SHA, "again": again},
        "T11": {"attempt_n": 1, "outcome": "created", "ticket_key": "PROJ-7"},
        "T12": {"attempt_n": 1},
        "T13": {"attempt_n": 1},
        "T14": {"attempt_n": 1},
        "T15": {"ticket_key": "PROJ-7"},
        "T16": {"step": "failed"},
        "T17": {"succeeded": True},
        "T18": {"live": False},
        "T19": {"live": False, "locked": False, "cutoff": "9999-01-01T00:00:00.000000Z"},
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


@pytest.mark.parametrize(("tid", "status"), _cases())
def test_every_row_of_the_interface_table_moves_along_its_edge(
    store: Store, tid: str, status: str | None
) -> None:
    before = None if status is None else build(store, status)
    result = apply(store.conn, D0, tid, **_inputs(tid, status))
    assert isinstance(result, Applied)
    assert result.transition == tid
    assert result.before == status
    assert not store.conn.in_transaction
    stored = get_draft(store.conn, D0)
    assert stored == result.draft
    allowed: set[str | None] = set()
    for target in DOC[tid].targets:
        if target == "unchanged":
            allowed.add(status)
        elif target == "deleted":
            allowed.add(None)
        elif target == "rest_status":
            assert stored is not None
            allowed.add(rest_status(stored))
        else:
            allowed.add(target)
    assert (None if stored is None else stored.status) in allowed
    if tid in ("T4", "T7", "T8", "T14"):
        assert before is not None
        unchanged(store, before)
        assert not result.changed
    if before is not None and stored is not None:
        # attempts are append-only: the old rows keep their identity, only T10 appends
        old = [(a.n, a.generation, a.key, a.attempt_id, a.plan_sha256) for a in before.attempts]
        new = [(a.n, a.generation, a.key, a.attempt_id, a.plan_sha256) for a in stored.attempts]
        assert new[: len(old)] == old
        assert len(new) - len(old) == (1 if tid == "T10" else 0)
        # generation moves only under --again
        again = _inputs(tid, status).get("again", False)
        assert stored.generation == before.generation + (1 if again else 0)
        # the seed and the draft's identity never move
        assert (stored.seed, stored.created_at, stored.site, stored.project) == (
            before.seed,
            before.created_at,
            before.site,
            before.project,
        )


@pytest.mark.parametrize(("tid", "status"), _negatives())
def test_a_pair_the_table_does_not_allow_raises_and_changes_nothing(
    store: Store, tid: str, status: str
) -> None:
    before = build(store, status)
    with pytest.raises(UndefinedTransition) as info:
        apply(store.conn, D0, tid, **_inputs(tid, status))
    assert info.value.code == "internal"
    assert info.value.exit_code == 1
    unchanged(store, before)


def test_t1_on_an_existing_row_is_undefined_and_changes_nothing(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T1", **_inputs("T1", None))
    unchanged(store, before)


def test_an_unknown_transition_name_is_an_internal_error(store: Store) -> None:
    before = build(store, "ready")
    for name in ("T0", "T20", "t5", "", "T5 ", "T5\n", "T5;DROP", None, 5):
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
        apply(store.conn, D0, "T3", run_token="tok-new", status="failed")
    unchanged(store, before)


def test_apply_refuses_to_nest_in_a_caller_transaction(store: Store) -> None:
    before = build(store, "ready")
    store.conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StateError):
            apply(store.conn, D0, "T3", run_token="tok-new")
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
        apply(store.conn, D0, "T3", check_lease=foreign, run_token="tok-new")
    assert info.value.code == "unavailable"
    unchanged(store, before)


def test_the_lease_check_runs_inside_the_write_transaction(store: Store) -> None:
    build(store, "failed")
    seen: list[bool] = []

    def check(conn: sqlite3.Connection) -> None:
        seen.append(conn.in_transaction)

    apply(store.conn, D0, "T3", check_lease=check, run_token="tok-new")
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
        run_token="tok-1",
        seed=seed,
        repo="host/org/repo",
        type="Bug",
    )
    row = result.draft
    assert row is not None
    assert (row.status, row.origin, row.run_token, row.attempts) == (
        "drafting",
        "headless",
        "tok-1",
        (),
    )
    assert row.seed == seed
    assert row.generation == 0
    assert row.repo == "host/org/repo"


def test_t1_with_a_bad_value_writes_nothing(store: Store) -> None:
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T1", origin="sideways", site="main", project="PROJ", run_token="t")
    assert get_draft(store.conn, D0) is None
    assert not store.conn.in_transaction


def test_t2_deletes_the_row_of_a_new_draft(store: Store) -> None:
    build(store, "drafting")
    result = apply(store.conn, D0, "T2", run_token="tok-0")
    assert result.draft is None
    assert get_draft(store.conn, D0) is None


def test_t2_keeps_the_row_as_failed_when_the_agent_teardown_failed(store: Store) -> None:
    build(store, "drafting")
    result = apply(store.conn, D0, "T2", run_token="tok-0", agent_id="ag-abcdefgh")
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
        apply(store.conn, D0, "T2", run_token="tok-0")
    unchanged(store, before)


def test_t2_with_another_runs_token_changes_nothing(store: Store) -> None:
    before = build(store, "drafting")
    with pytest.raises(StateError):
        apply(store.conn, D0, "T2", run_token="someone-else")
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
    row = apply(store.conn, D0, "T3", run_token="tok-new").draft
    assert row is not None
    assert row.status == after
    assert row.run_token == "tok-new"
    assert (row.artifact, row.attempts, row.failure) == (
        before.artifact,
        before.attempts,
        before.failure,
    )
    assert (row.title, row.body_md, row.generation) == (before.title, before.body_md, 0)


def test_t3_on_a_ready_draft_with_a_failure_keeps_ready_and_the_failure(store: Store) -> None:
    build(store, "ready")
    update_draft(store.conn, D0, {"failure": Failure("needs_human", "blocked")})
    row = apply(store.conn, D0, "T3", run_token="tok-new").draft
    assert row is not None
    assert row.status == "ready"
    assert row.failure == Failure("needs_human", "blocked")


def test_t3_refuses_to_reuse_the_old_token(store: Store) -> None:
    before = build(store, "failed")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T3", run_token="tok-0")
    unchanged(store, before)


def test_origin_goes_from_interactive_to_headless_at_t3(store: Store) -> None:
    build(store, "failed")
    row = apply(store.conn, D0, "T3", run_token="tok-new", headless=True).draft
    assert row is not None
    assert row.origin == "headless"


def test_an_interactive_continuation_never_relabels_a_headless_draft(store: Store) -> None:
    build(store, "failed", origin="headless")
    row = apply(store.conn, D0, "T3", run_token="tok-new", headless=False).draft
    assert row is not None
    assert row.origin == "headless"
    row = apply(store.conn, D0, "T5", content=content(), run_headless=False).draft
    assert row is not None
    assert row.origin == "headless"
    row = apply(store.conn, D0, "T3", run_token="tok-3", headless=False).draft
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
        apply(store.conn, D0, "T5", content=content(), run_token="stale")
    assert info.value.code == "unavailable"
    unchanged(store, before)
    apply(store.conn, D0, "T5", content=content(), run_token="tok-0")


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
    apply(store.conn, D0, "T3", run_token="tok-new")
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
def test_t8_reports_the_refusal_and_writes_nothing(store: Store, status: str, reason: str) -> None:
    before = build(store, status)
    result = apply(store.conn, D0, "T8")
    assert result.refusal == reason
    assert not result.changed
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
            assert (info.value.code, info.value.exit_code) == ("attempt_recorded", 20)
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
    import hashlib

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
    assert (info.value.code, info.value.exit_code) == ("already_created", 20)
    unchanged(store, before)


def test_t10_again_from_ready_is_an_invalid_combination(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T10", plan_sha256=SHA, again=True)
    assert (info.value.code, info.value.exit_code) == ("invalid_combination", 2)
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


def test_t15_under_again_sets_the_new_generation_first(store: Store) -> None:
    build(store, "unknown")
    row = apply(
        store.conn, D0, "T15", ticket_key="PROJ-7", again=True, sprint_selector="next"
    ).draft
    assert row is not None
    assert row.generation == 1
    assert row.created_key == "PROJ-7"
    assert row.sprint == Sprint(selector="next", step="pending")
    assert row.attempts[0].outcome == "unknown"  # generation 0 is not the accepted generation


def test_t15_again_from_ready_is_an_invalid_combination(store: Store) -> None:
    before = build(store, "ready")
    with pytest.raises(Refused):
        apply(store.conn, D0, "T15", ticket_key="PROJ-7", again=True)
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
    assert (info.value.code, info.value.exit_code) == ("live", 20)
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
    assert info.value.code == "retained"
    unchanged(store, before)
    apply(store.conn, D0, "T19", live=False, locked=False, cutoff="2026-01-02T03:04:05.123457Z")
    assert get_draft(store.conn, D0) is None


def test_t19_skips_a_locked_or_live_draft_and_a_failed_teardown_keeps_the_row(
    store: Store,
) -> None:
    before = build(store, "ready")
    cutoff = "9999-01-01T00:00:00.000000Z"
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T19", live=False, locked=True, cutoff=cutoff)
    assert (info.value.code, info.value.exit_code) == ("locked", 12)
    with pytest.raises(Refused) as info:
        apply(store.conn, D0, "T19", live=True, locked=False, cutoff=cutoff)
    assert (info.value.code, info.value.exit_code) == ("live", 20)
    result = apply(
        store.conn, D0, "T19", live=False, locked=False, cutoff=cutoff, teardown_failed=True
    )
    assert result.refusal == "teardown_failed"
    unchanged(store, before)


# --- whole-flow invariants -------------------------------------------------------------


def test_a_run_never_destroys_a_stored_artifact(store: Store) -> None:
    before = build(store, "ready")
    steps: list[Callable[[], Applied]] = [
        lambda: apply(store.conn, D0, "T3", run_token="tok-a", headless=True),
        lambda: apply(store.conn, D0, "T6", failure=Failure("outcome", "timeout")),
        lambda: apply(store.conn, D0, "T3", run_token="tok-b"),
        lambda: apply(store.conn, D0, "T6", failure=Failure("no_report", "exited-unreported")),
    ]
    for step in steps:
        row = step().draft
        assert row is not None
        assert row.status == "ready"
        assert row.artifact == before.artifact
        assert (row.title, row.body_md, row.type) == (before.title, before.body_md, before.type)


def test_a_full_create_flow_walks_the_table(store: Store) -> None:
    apply(store.conn, D0, "T1", origin="interactive", site="main", project="PROJ", run_token="t1")
    apply(store.conn, D0, "T5", content=content())
    apply(store.conn, D0, "T9", edits={"title": "Edited"})
    apply(store.conn, D0, "T10", plan_sha256=SHA)
    apply(store.conn, D0, "T14", attempt_n=1)
    assert _get(store).status == "unknown"
    apply(store.conn, D0, "T15", ticket_key="PROJ-5")
    row = _get(store)
    assert (row.status, row.created_key, row.title) == ("created", "PROJ-5", "Edited")
    apply(store.conn, D0, "T18", live=False)
    assert get_draft(store.conn, D0) is None


def test_the_module_names_the_lease_seam() -> None:
    doc = transitions.__doc__ or ""
    assert "lease" in doc
    assert "TODO(#12)" in (Path(transitions.__file__).read_text(encoding="utf-8"))
