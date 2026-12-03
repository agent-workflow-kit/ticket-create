"""Draft and attempt storage: record fields, seed, warnings, attempts and rest_status."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from ticket_create import drafts
from ticket_create.drafts import (
    ArtifactRef,
    Attempt,
    Draft,
    DraftWarning,
    Failure,
    Seed,
    Sprint,
    dedupe_key,
    delete_draft,
    draft_json,
    get_draft,
    insert_attempt,
    insert_draft,
    resolve_attempt,
    resolve_unknown_attempts,
    rest_status,
    update_draft,
)
from ticket_create.state import MIGRATIONS, StateError, Store, open_store

ROOT = Path(__file__).parent.parent
DEFS_DOC = json.loads((ROOT / "schemas" / "defs.json").read_text())
V1_FIXTURE = Path(__file__).parent / "fixtures" / "state-v1.sql"

D0 = "0123456789abcdef0123456789abcdef"
D1 = "fedcba9876543210fedcba9876543210"
NOW = "2026-01-02T03:04:05.123456Z"
LATER = "2026-01-02T03:04:06Z"
SHA = "a" * 64


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    with open_store(env) as s:
        yield s


def make(store: Store, draft_id: str = D0, **kw: object) -> Draft:
    args: dict[str, object] = {
        "draft_id": draft_id,
        "origin": "interactive",
        "site": "main",
        "project": "PROJ",
        "run_token": "tok-1",
        "now": NOW,
    }
    args.update(kw)
    return insert_draft(store.conn, **args)  # type: ignore[arg-type]


def attempt(store: Store, draft_id: str = D0, **kw: object) -> Attempt:
    args: dict[str, object] = {"plan_sha256": SHA, "body_sha256": "b" * 64, "now": NOW}
    args.update(kw)
    return insert_attempt(store.conn, draft_id, **args)  # type: ignore[arg-type]


def draft_validator() -> Draft202012Validator:
    reg: Registry = Registry().with_resource(DEFS_DOC["$id"], Resource.from_contents(DEFS_DOC))
    return Draft202012Validator({"$ref": f"{DEFS_DOC['$id']}#/$defs/draft"}, registry=reg)


# --- dedupe key ------------------------------------------------------------------


def test_dedupe_key_generation_zero_has_no_suffix() -> None:
    assert dedupe_key(D0, 0) == f"ticket-create:{D0}"


def test_dedupe_key_after_again_has_the_generation() -> None:
    assert dedupe_key(D0, 1) == f"ticket-create:{D0}:1"
    assert dedupe_key(D0, 1000000) == f"ticket-create:{D0}:1000000"


@pytest.mark.parametrize("generation", [0, 1, 2, 9, 10, 123456, 1000000])
def test_dedupe_key_matches_the_pinned_grammar(generation: int) -> None:
    pattern = DEFS_DOC["$defs"]["dedupe_key"]["pattern"]
    assert re.fullmatch(pattern, dedupe_key(D1, generation))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "title",
        D0.upper(),
        D0[:-1],
        D0 + "0",
        D0 + "\n",
        "ticket-create:" + D0,
        "Bug: login " + "0" * 21,
        "é" * 32,
    ],
)
def test_dedupe_key_refuses_a_draft_id_that_is_not_32_lowercase_hex(bad: str) -> None:
    with pytest.raises(ValueError):
        dedupe_key(bad, 0)


@pytest.mark.parametrize("generation", [-1, 1000001, True, 1.0, "1"])
def test_dedupe_key_refuses_a_bad_generation(generation: object) -> None:
    with pytest.raises(ValueError):
        dedupe_key(D0, generation)  # type: ignore[arg-type]


# --- insert and read -------------------------------------------------------------


def test_a_new_draft_has_the_documented_defaults(store: Store) -> None:
    made = make(store)
    got = get_draft(store.conn, D0)
    assert got == made
    assert got is not None
    assert got.status == "drafting"
    assert got.origin == "interactive"
    assert (got.site, got.project) == ("main", "PROJ")
    assert got.created_at == got.updated_at == NOW
    for name in (
        "repo",
        "type",
        "title",
        "body_md",
        "parent",
        "assignee",
        "notes",
        "agent_id",
        "artifact",
        "failure",
        "created_key",
        "created_url",
    ):
        assert asdict(got)[name] is None, name
    assert got.ticket_labels == ()
    assert got.fields == {}
    assert got.overrides == ()
    assert got.warnings == ()
    assert got.generation == 0
    assert got.sprint == Sprint(None, None, None, None, "none")
    assert got.seed == Seed(None, None, None, False, 0)
    assert got.attempts == ()
    assert got.run_token == "tok-1"


def test_get_draft_of_a_missing_id_is_none(store: Store) -> None:
    assert get_draft(store.conn, D0) is None


def test_the_seed_round_trips_unchanged(store: Store) -> None:
    seed = Seed(
        type="Story", parent="PROJ-12", ticket_labels=("a", "b.c"), has_seed=True, seed_bytes=812
    )
    make(store, seed=seed)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert got.seed == seed
    raw = store.conn.execute("SELECT seed FROM drafts").fetchone()[0]
    assert json.loads(raw) == {
        "type": "Story",
        "parent": "PROJ-12",
        "ticket_labels": ["a", "b.c"],
        "has_seed": True,
        "seed_bytes": 812,
        "placement": "here",
        "term_placement": None,
    }


def test_a_window_seed_round_trips_with_its_term_placement(store: Store) -> None:
    seed = Seed(None, None, None, True, 3, placement="window", term_placement="side")
    make(store, seed=seed)
    got = get_draft(store.conn, D0)
    assert got is not None and got.seed == seed
    raw = store.conn.execute("SELECT seed FROM drafts").fetchone()[0]
    assert json.loads(raw)["placement"] == "window"
    assert json.loads(raw)["term_placement"] == "side"


def test_a_seed_stored_before_placement_existed_reads_as_here(store: Store) -> None:
    make(store)
    legacy = (
        '{"type": null, "parent": null, "ticket_labels": null, "has_seed": true, "seed_bytes": 4}'
    )
    store.conn.execute("DROP TRIGGER drafts_seed_is_written_once")
    store.conn.execute("UPDATE drafts SET seed = ?", (legacy,))
    got = get_draft(store.conn, D0)
    assert got is not None
    assert (got.seed.placement, got.seed.term_placement) == ("here", None)


@pytest.mark.parametrize(
    "bad",
    [
        dict(placement="tab"),
        dict(placement=""),
        dict(placement=None),
        dict(term_placement="--evil"),
        dict(term_placement=""),
        dict(placement="window", term_placement="a b"),
        dict(placement="here", term_placement="side"),
    ],
)
def test_the_writer_refuses_a_seed_with_a_bad_placement(
    store: Store, bad: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="seed"):
        make(store, seed=Seed(None, None, None, False, 0, **bad))  # type: ignore[arg-type]


def test_a_seed_with_no_labels_given_keeps_null_not_an_empty_list(store: Store) -> None:
    make(store, seed=Seed(None, None, None, True, 3))
    got = get_draft(store.conn, D0)
    assert got is not None and got.seed.ticket_labels is None


def test_the_seed_never_holds_the_idea_text(store: Store) -> None:
    make(store, seed=Seed(None, None, None, True, 20))
    raw = store.conn.execute("SELECT seed FROM drafts").fetchone()[0]
    assert set(json.loads(raw)) == {
        "type", "parent", "ticket_labels", "has_seed", "seed_bytes", "placement", "term_placement",
    }  # fmt: skip


def test_the_seed_is_written_once_by_the_api(store: Store) -> None:
    make(store, seed=Seed("Bug", None, None, False, 0))
    with pytest.raises(ValueError, match="seed"):
        update_draft(store.conn, D0, {"seed": Seed("Task", None, None, False, 0)})
    got = get_draft(store.conn, D0)
    assert got is not None and got.seed.type == "Bug"


def test_the_seed_cannot_be_changed_by_a_raw_update(store: Store) -> None:
    make(store, seed=Seed("Bug", None, None, False, 0))
    with pytest.raises(sqlite3.IntegrityError, match="seed"):
        store.conn.execute("UPDATE drafts SET seed = '{}' WHERE draft_id = ?", (D0,))
    got = get_draft(store.conn, D0)
    assert got is not None and got.seed.type == "Bug"


def test_other_columns_can_still_be_updated_by_a_raw_update(store: Store) -> None:
    make(store)
    store.conn.execute("UPDATE drafts SET title = 'x' WHERE draft_id = ?", (D0,))
    got = get_draft(store.conn, D0)
    assert got is not None and got.title == "x"


def test_a_draft_id_cannot_be_renamed(store: Store) -> None:
    make(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE drafts SET draft_id = ? WHERE draft_id = ?", (D1, D0))


@pytest.mark.parametrize("length", [0, 1, 1400])
def test_a_warning_value_is_stored_and_read_back_whole(store: Store, length: int) -> None:
    value = ", ".join(f"label{i}" for i in range(length))[:length]
    assert len(value) == length
    make(store)
    warning = DraftWarning("fixed_field_changed", "ticket_labels", value)
    assert update_draft(store.conn, D0, {"warnings": (warning,)}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert got.warnings == (warning,)
    assert got.warnings[0].value is not None and len(got.warnings[0].value) == length


def test_warnings_round_trip_with_nulls_and_hostile_values(store: Store) -> None:
    make(store)
    warnings = (
        DraftWarning("fixed_field_changed", "type", None),
        DraftWarning("fixed_field_changed", "parent", 'PROJ-1"\\\u0000\n {"a": [1]}'),
        DraftWarning("fixed_field_changed", "ticket_labels", "\U0001f600 ퟿ ' OR 1=1 --"),
    )
    assert update_draft(store.conn, D0, {"warnings": warnings}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.warnings == warnings


def test_warnings_are_replaced_not_appended(store: Store) -> None:
    make(store)
    first = (DraftWarning("fixed_field_changed", "type", "Bug"),)
    second = (DraftWarning("fixed_field_changed", "parent", "PROJ-9"),)
    update_draft(store.conn, D0, {"warnings": first}, now=LATER)
    update_draft(store.conn, D0, {"warnings": second}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.warnings == second
    update_draft(store.conn, D0, {"warnings": ()}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.warnings == ()


def test_a_warning_with_a_field_outside_the_closed_set_is_refused(store: Store) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(
            store.conn, D0, {"warnings": (DraftWarning("fixed_field_changed", "title", "x"),)}
        )


HOSTILE_TEXTS = [
    "",
    "plain",
    "line1\nline2\n\ttabbed",
    "emoji \U0001f600 and combining é and Hebrew שלום text",
    "'; DROP TABLE drafts; --",
    '{"json": true, "list": [1, 2, 3]}',
    "x" * 4096,
    "  ",
]


@pytest.mark.parametrize("text", HOSTILE_TEXTS)
def test_text_fields_round_trip_exactly(store: Store, text: str) -> None:
    make(store)
    # the schema takes a one-line title of 1 to 255 characters
    title = text[:255] if text and "\n" not in text else "t"
    changes = {"title": title, "body_md": text, "notes": text, "assignee": "someone"}
    assert update_draft(store.conn, D0, changes, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert (got.title, got.body_md, got.notes, got.assignee) == (title, text, text, "someone")


def test_an_empty_string_is_not_null(store: Store) -> None:
    make(store)
    update_draft(store.conn, D0, {"notes": "", "body_md": ""}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and (got.notes, got.body_md) == ("", "")


def test_text_that_is_not_valid_unicode_is_refused_not_stored(store: Store) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, {"title": "a\ud800b"}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.title is None


def test_json_fields_round_trip_hostile_values(store: Store) -> None:
    make(store)
    fields = {"Story points": 3, "nul\u0000key": "v\u0000", "list": ["a", "\u0000", "é"]}
    labels = ("a", "b")
    update_draft(
        store.conn,
        D0,
        {"fields": fields, "ticket_labels": labels, "overrides": ("title", "body")},
        now=LATER,
    )
    got = get_draft(store.conn, D0)
    assert got is not None
    assert got.fields == fields
    assert got.ticket_labels == labels
    assert got.overrides == ("title", "body")


def test_untrusted_text_is_never_formatted_into_sql(store: Store) -> None:
    make(store)
    evil = "x'); DROP TABLE attempts; --"
    update_draft(store.conn, D0, {"title": evil}, now=LATER)
    attempt(store)
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1
    assert get_draft(store.conn, evil) is None
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, {"title = 'x', status": "ready"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, {"title": "x"}, expect={"status = 'ready' OR 1": 1})


def test_sprint_failure_and_artifact_round_trip(store: Store) -> None:
    make(store)
    sprint = Sprint("next", "42", "Sprint \u0000 42", "board-1", "pending")
    failure = Failure("artifact_invalid", "done", "schema")
    artifact = ArtifactRef("c" * 64, 1234)
    update_draft(
        store.conn,
        D0,
        {"sprint": sprint, "failure": failure, "artifact": artifact},
        now=LATER,
    )
    got = get_draft(store.conn, D0)
    assert got is not None
    assert (got.sprint, got.failure, got.artifact) == (sprint, failure, artifact)
    update_draft(store.conn, D0, {"failure": None, "artifact": None}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.failure is None and got.artifact is None


def test_failure_without_a_detail_round_trips(store: Store) -> None:
    make(store)
    failure = Failure("no_report", None, None)
    update_draft(store.conn, D0, {"failure": failure}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.failure == failure


@pytest.mark.parametrize(
    "stored",
    [
        '{"unknown_key": 1}',
        '{"has_seed": "yes"}',
        '{"seed_bytes": -1}',
        '{"placement": "tab"}',
        '{"placement": 1}',
        '{"term_placement": "--evil"}',
        '{"placement": "here", "term_placement": "side"}',
        "[]",
        '{"ticket_labels": "a"}',
    ],
)
def test_a_seed_of_the_wrong_shape_is_a_state_error_that_does_not_echo_it(
    store: Store, stored: str
) -> None:
    make(store)
    store.conn.execute("DROP TRIGGER drafts_seed_is_written_once")
    store.conn.execute("UPDATE drafts SET seed = ?", (stored,))
    with pytest.raises(StateError) as info:
        get_draft(store.conn, D0)
    assert info.value.exit_code == 1
    assert "unknown_key" not in str(info.value)


# --- conditional updates ----------------------------------------------------------


def test_update_sets_updated_at_and_keeps_created_at(store: Store) -> None:
    make(store)
    assert update_draft(store.conn, D0, {"status": "ready"}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert (got.created_at, got.updated_at, got.status) == (NOW, LATER, "ready")


def test_update_with_a_failed_condition_changes_nothing(store: Store) -> None:
    make(store)
    done = update_draft(
        store.conn, D0, {"status": "ready"}, expect={"run_token": "other"}, now=LATER
    )
    assert done is False
    got = get_draft(store.conn, D0)
    assert got is not None and (got.status, got.updated_at) == ("drafting", NOW)


def test_update_condition_on_status_and_generation(store: Store) -> None:
    make(store)
    assert update_draft(
        store.conn,
        D0,
        {"status": "ready"},
        expect={"status": "drafting", "generation": 0, "run_token": "tok-1"},
        now=LATER,
    )
    assert not update_draft(
        store.conn, D0, {"status": "failed"}, expect={"status": "drafting"}, now=LATER
    )


def test_update_condition_can_test_for_null(store: Store) -> None:
    make(store)
    assert update_draft(store.conn, D0, {"created_key": "PROJ-1"}, expect={"created_key": None})
    assert not update_draft(store.conn, D0, {"created_key": "PROJ-2"}, expect={"created_key": None})
    got = get_draft(store.conn, D0)
    assert got is not None and got.created_key == "PROJ-1"


def test_update_of_a_missing_draft_is_false(store: Store) -> None:
    assert update_draft(store.conn, D0, {"status": "ready"}) is False


@pytest.mark.parametrize(
    "changes",
    [
        {"nope": 1},
        {"draft_id": D1},
        {"created_at": NOW},
        {"seed": Seed(None, None, None, False, 0)},
        {"attempts": ()},
        {"status": "bogus"},
        {"origin": "robot"},
        {"generation": -1},
        {"generation": True},
        {},
    ],
)
def test_update_refuses_what_it_must_not_change(store: Store, changes: dict[str, object]) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, changes)
    got = get_draft(store.conn, D0)
    assert got is not None and got.updated_at == NOW


def test_update_inside_a_caller_transaction_rolls_back(store: Store) -> None:
    make(store)
    store.conn.execute("BEGIN IMMEDIATE")
    update_draft(store.conn, D0, {"status": "ready"}, now=LATER)
    attempt(store)
    store.conn.execute("ROLLBACK")
    got = get_draft(store.conn, D0)
    assert got is not None and got.status == "drafting" and got.attempts == ()


def test_delete_draft_removes_the_row_and_its_attempts(store: Store) -> None:
    make(store)
    attempt(store)
    attempt(store)
    assert delete_draft(store.conn, D0) is True
    assert get_draft(store.conn, D0) is None
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
    assert delete_draft(store.conn, D0) is False


# --- attempts ---------------------------------------------------------------------


def test_an_attempt_starts_unknown_with_the_key_of_the_current_generation(store: Store) -> None:
    make(store)
    first = attempt(store)
    assert first.n == 1
    assert first.outcome == "unknown"
    assert first.generation == 0
    assert first.key == f"ticket-create:{D0}"
    assert (first.site, first.project) == ("main", "PROJ")
    assert first.plan_sha256 == SHA
    assert first.ticket_key is None and first.ticketctl_attempt_id is None
    assert first.started_at == NOW
    assert re.fullmatch(DEFS_DOC["$defs"]["attempt_id"]["pattern"], first.attempt_id)


def test_attempt_numbers_count_up_and_follow_the_generation(store: Store) -> None:
    make(store)
    a1 = attempt(store)
    update_draft(store.conn, D0, {"generation": 1}, now=LATER)
    a2 = attempt(store)
    assert (a1.n, a2.n) == (1, 2)
    assert a2.generation == 1
    assert a2.key == f"ticket-create:{D0}:1"
    assert a1.attempt_id != a2.attempt_id
    got = get_draft(store.conn, D0)
    assert got is not None and got.attempts == (a1, a2)


def test_an_attempt_for_a_missing_draft_is_refused(store: Store) -> None:
    with pytest.raises(ValueError):
        attempt(store)


def test_an_attempt_uses_the_site_and_project_of_the_draft_row(store: Store) -> None:
    make(store, site="other", project="ZED")
    got = attempt(store)
    assert (got.site, got.project) == ("other", "ZED")


def test_resolving_an_attempt_overwrites_unknown_once(store: Store) -> None:
    make(store)
    attempt(store)
    done = resolve_attempt(
        store.conn, D0, 1, "created", ticket_key="PROJ-5", ticketctl_attempt_id="tc-1", now=LATER
    )
    assert done is True
    got = get_draft(store.conn, D0)
    assert got is not None
    only = got.attempts[0]
    assert (only.outcome, only.ticket_key, only.ticketctl_attempt_id) == (
        "created",
        "PROJ-5",
        "tc-1",
    )
    assert resolve_attempt(store.conn, D0, 1, "failed", now=LATER) is False
    assert resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-6", now=LATER) is False
    again = get_draft(store.conn, D0)
    assert again is not None and again.attempts[0].ticket_key == "PROJ-5"


@pytest.mark.parametrize("outcome", ["created", "reused", "failed"])
def test_every_definite_outcome_can_overwrite_unknown(store: Store, outcome: str) -> None:
    make(store)
    attempt(store)
    key = None if outcome == "failed" else "PROJ-1"
    assert resolve_attempt(store.conn, D0, 1, outcome, ticket_key=key, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.attempts[0].outcome == outcome


@pytest.mark.parametrize("outcome", ["unknown", "bogus", "", None])
def test_resolving_to_anything_but_a_definite_outcome_is_refused(
    store: Store, outcome: object
) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError):
        resolve_attempt(store.conn, D0, 1, outcome, now=LATER)  # type: ignore[arg-type]


def test_an_attempt_row_cannot_change_after_its_call_ended(store: Store) -> None:
    make(store)
    attempt(store)
    resolve_attempt(store.conn, D0, 1, "failed", now=LATER)
    for column, value in [
        ("outcome", "created"),
        ("outcome", "unknown"),
        ("ticket_key", "PROJ-1"),
        ("ticketctl_attempt_id", "x"),
        ("key", "k"),
        ("body_sha256", SHA),
        ("ended_at", "t"),
        ("n", 9),
    ]:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            store.conn.execute(f"UPDATE attempts SET {column} = ?", (value,))  # noqa: S608
    row = store.conn.execute("SELECT outcome, ticket_key FROM attempts").fetchone()
    assert row == ("failed", None)


@pytest.mark.parametrize(
    "column,value",
    [
        ("draft_id", D1),
        ("n", 7),
        ("generation", 5),
        ("site", "other"),
        ("project", "OTHER"),
        ("attempt_id", "zzz"),
        ("key", "ticket-create:other"),
        ("plan_sha256", "d" * 64),
        ("body_sha256", "d" * 64),
        ("started_at", "2020-01-01T00:00:00Z"),
    ],
)
def test_the_identity_of_an_unknown_attempt_cannot_change_either(
    store: Store, column: str, value: object
) -> None:
    make(store)
    make(store, D1)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute(f"UPDATE attempts SET {column} = ?", (value,))  # noqa: S608


def test_an_unknown_attempt_can_only_gain_the_answer_columns(store: Store) -> None:
    make(store)
    attempt(store)
    store.conn.execute(
        "UPDATE attempts SET outcome = 'reused', ticket_key = 'PROJ-1', "
        "ticketctl_attempt_id = 'x', ended_at = 'now'"
    )
    row = store.conn.execute("SELECT outcome, ended_at FROM attempts").fetchone()
    assert row == ("reused", "now")


def test_an_attempt_row_cannot_be_deleted_on_its_own(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("DELETE FROM attempts")
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-1", now=LATER)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("DELETE FROM attempts WHERE draft_id = ?", (D0,))
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


def test_attempts_are_deleted_with_their_draft_even_when_resolved(store: Store) -> None:
    make(store)
    make(store, D1)
    attempt(store)
    attempt(store, D1)
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-1", now=LATER)
    store.conn.execute("DELETE FROM drafts WHERE draft_id = ?", (D0,))
    rows = store.conn.execute("SELECT draft_id FROM attempts").fetchall()
    assert rows == [(D1,)]


def test_attempts_of_other_drafts_are_not_touched(store: Store) -> None:
    make(store)
    make(store, D1)
    attempt(store)
    attempt(store, D1)
    assert resolve_attempt(store.conn, D0, 1, "failed", now=LATER)
    other = get_draft(store.conn, D1)
    assert other is not None and other.attempts[0].outcome == "unknown"


def test_resolving_a_missing_attempt_is_false(store: Store) -> None:
    make(store)
    assert resolve_attempt(store.conn, D0, 3, "failed", now=LATER) is False


def test_accept_resolves_every_unknown_attempt_of_the_current_generation(store: Store) -> None:
    make(store)
    attempt(store)
    attempt(store)
    resolve_attempt(store.conn, D0, 2, "failed", now=LATER)
    update_draft(store.conn, D0, {"generation": 1}, now=LATER)
    attempt(store)
    attempt(store)
    count = resolve_unknown_attempts(store.conn, D0, 1, "PROJ-7", now=LATER)
    assert count == 2
    got = get_draft(store.conn, D0)
    assert got is not None
    outcomes = [(a.generation, a.outcome, a.ticket_key) for a in got.attempts]
    assert outcomes == [
        (0, "unknown", None),
        (0, "failed", None),
        (1, "reused", "PROJ-7"),
        (1, "reused", "PROJ-7"),
    ]
    assert resolve_unknown_attempts(store.conn, D0, 1, "PROJ-7", now=LATER) == 0


def test_attempts_hold_only_hashes_and_ids_never_draft_text(store: Store) -> None:
    make(store)
    update_draft(store.conn, D0, {"title": "SECRET-TITLE", "body_md": "SECRET-BODY"}, now=LATER)
    attempt(store)
    row = store.conn.execute("SELECT * FROM attempts").fetchone()
    assert not any(isinstance(v, str) and "SECRET" in v for v in row)


# --- rest_status -------------------------------------------------------------------


def rest(store: Store) -> str:
    got = get_draft(store.conn, D0)
    assert got is not None
    return rest_status(got)


def test_rest_status_ready_without_a_ticket(store: Store) -> None:
    make(store)
    assert rest(store) == "ready"


def test_rest_status_ready_with_only_definite_failures(store: Store) -> None:
    make(store)
    attempt(store)
    resolve_attempt(store.conn, D0, 1, "failed", now=LATER)
    assert rest(store) == "ready"


def test_rest_status_created(store: Store) -> None:
    make(store)
    update_draft(store.conn, D0, {"created_key": "PROJ-1"}, now=LATER)
    assert rest(store) == "created"


@pytest.mark.parametrize("step,expected", [("none", "created"), ("done", "created")])
def test_rest_status_created_when_no_sprint_work_is_open(
    store: Store, step: str, expected: str
) -> None:
    make(store)
    update_draft(
        store.conn,
        D0,
        {"created_key": "PROJ-1", "sprint": Sprint("open", None, None, None, step)},
        now=LATER,
    )
    assert rest(store) == expected


@pytest.mark.parametrize("step", ["failed", "pending"])
def test_rest_status_sprint_failed(store: Store, step: str) -> None:
    make(store)
    update_draft(
        store.conn,
        D0,
        {"created_key": "PROJ-1", "sprint": Sprint("open", None, None, None, step)},
        now=LATER,
    )
    assert rest(store) == "sprint_failed"


def test_rest_status_sprint_step_without_a_ticket_is_ready(store: Store) -> None:
    make(store)
    update_draft(store.conn, D0, {"sprint": Sprint("open", None, None, None, "pending")}, now=LATER)
    assert rest(store) == "ready"


def test_rest_status_unknown_attempt_wins_over_everything(store: Store) -> None:
    make(store)
    attempt(store)
    update_draft(
        store.conn,
        D0,
        {"created_key": "PROJ-1", "sprint": Sprint("open", None, None, None, "failed")},
        now=LATER,
    )
    assert rest(store) == "unknown"


def test_rest_status_ignores_unknown_attempts_of_older_generations(store: Store) -> None:
    make(store)
    attempt(store)
    update_draft(store.conn, D0, {"generation": 1}, now=LATER)
    assert rest(store) == "ready"
    attempt(store)
    assert rest(store) == "unknown"
    resolve_attempt(store.conn, D0, 2, "created", ticket_key="PROJ-3", now=LATER)
    update_draft(store.conn, D0, {"created_key": "PROJ-3"}, now=LATER)
    assert rest(store) == "created"


def test_rest_status_with_mixed_attempts_across_generations(store: Store) -> None:
    make(store)
    attempt(store)  # gen 0, stays unknown
    resolve_attempt(store.conn, D0, 1, "failed", now=LATER)
    update_draft(store.conn, D0, {"generation": 2}, now=LATER)
    attempt(store)  # gen 2 n=2 unknown
    attempt(store)  # gen 2 n=3
    resolve_attempt(store.conn, D0, 2, "reused", ticket_key="PROJ-1", now=LATER)
    assert rest(store) == "unknown"  # n=3 still unknown
    resolve_attempt(store.conn, D0, 3, "failed", now=LATER)
    assert rest(store) == "ready"


# --- show --json -------------------------------------------------------------------


def full_draft(store: Store) -> None:
    make(
        store,
        repo="git.example.invalid/group/project",
        type="Story",
        seed=Seed("Story", "PROJ-1", ("a",), True, 40),
    )
    update_draft(
        store.conn,
        D0,
        {
            "status": "ready",
            "title": "Title é",
            "body_md": "Body\n\nmore",
            "parent": "PROJ-1",
            "assignee": "someone",
            "ticket_labels": ("a",),
            "fields": {"Story points": 3},
            "notes": "n",
            "overrides": ("title",),
            "warnings": (DraftWarning("fixed_field_changed", "type", "Bug"),),
            "agent_id": "ag-abcdefgh",
            "artifact": ArtifactRef("c" * 64, 99),
            "failure": Failure("needs_human", "needs-input", None),
            "created_key": "PROJ-2",
            "created_url": "https://tickets.example.invalid/browse/PROJ-2",
            "sprint": Sprint("open", "7", "Sprint 7", "Board", "done"),
        },
        now=LATER,
    )
    attempt(store)
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-2", now=LATER)


def test_show_json_of_a_fresh_draft_validates_against_the_schema(store: Store) -> None:
    made = make(store)
    document = draft_json(made)
    assert list(draft_validator().iter_errors(document)) == []


def test_show_json_of_a_full_draft_validates_and_omits_the_run_token(store: Store) -> None:
    full_draft(store)
    got = get_draft(store.conn, D0)
    assert got is not None and got.run_token == "tok-1"
    document = draft_json(got)
    assert list(draft_validator().iter_errors(document)) == []
    assert "run_token" not in document
    assert "tok-1" not in json.dumps(document)
    assert "body_md" not in document
    assert document["sizes"] == {"title": len("Title é"), "body": len("Body\n\nmore")}
    assert document["body_sha256"] is not None and len(document["body_sha256"]) == 64
    assert document["attempts"][0]["outcome"] == "created"
    assert "ended_at" not in document["attempts"][0]


def test_show_json_with_the_body_includes_it_and_still_validates(store: Store) -> None:
    full_draft(store)
    got = get_draft(store.conn, D0)
    assert got is not None
    document = draft_json(got, include_body=True)
    assert document["body_md"] == "Body\n\nmore"
    assert list(draft_validator().iter_errors(document)) == []


def test_show_json_body_sha256_is_the_hash_of_body_md(store: Store) -> None:
    import hashlib

    full_draft(store)
    got = get_draft(store.conn, D0)
    assert got is not None
    expected = hashlib.sha256(b"Body\n\nmore").hexdigest()
    assert draft_json(got)["body_sha256"] == expected


# --- migration 2 -------------------------------------------------------------------


def test_the_migration_list_has_a_second_entry_for_drafts() -> None:
    assert len(MIGRATIONS) >= 2
    assert drafts is not None


def test_a_v1_database_with_rows_migrates_and_keeps_them(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    from ticket_create.state import ensure_state_dir

    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.executescript(V1_FIXTURE.read_text())
    before = conn.execute("SELECT count(*) FROM drafts").fetchone()[0]
    attempts_before = conn.execute("SELECT count(*) FROM attempts").fetchone()[0]
    conn.close()
    with open_store(env) as migrated:
        assert migrated.version == len(MIGRATIONS)
        assert migrated.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == before
        assert (
            migrated.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == attempts_before
        )
        names = {r[0] for r in migrated.conn.execute("SELECT name FROM sqlite_master")}
        assert "attempts_are_append_only_update" in names
        assert "attempts_are_append_only_delete" in names
        assert "drafts_seed_is_written_once" in names
    with open_store(env) as again:
        assert again.version == len(MIGRATIONS)
        assert again.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == before


def test_existing_v1_rows_are_covered_by_the_triggers_after_migration(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    from ticket_create.state import ensure_state_dir

    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.executescript(V1_FIXTURE.read_text())
    conn.close()
    with open_store(env) as store:
        row = store.conn.execute(
            "SELECT draft_id FROM attempts WHERE outcome != 'unknown' LIMIT 1"
        ).fetchone()
        if row is not None:
            with pytest.raises(sqlite3.IntegrityError):
                store.conn.execute("UPDATE attempts SET outcome = 'failed' WHERE draft_id = ?", row)


def test_migration_2_only_adds_it_never_edits_migration_1() -> None:
    from ticket_create import state

    assert state.MIGRATIONS[0] == state._V1
    assert isinstance(MIGRATIONS[1], tuple)
    for statement in MIGRATIONS[1]:
        assert (
            statement.lstrip()
            .upper()
            .startswith(("CREATE TRIGGER", "CREATE INDEX", "CREATE TABLE", "ALTER TABLE"))
        )


# --- the repo id length limit (issue #106) ---------------------------------------------------


def test_a_draft_row_takes_a_repo_id_of_255_characters_and_refuses_256(store: Store) -> None:
    ok = "h/" + "a" * 253
    assert make(store, repo=ok).repo == ok
    with pytest.raises(ValueError):
        make(store, draft_id=D1, repo=ok + "a")
    assert drafts.REPO_MAX == 255
