"""Round 1 fixes for the draft store: append-only bypasses and values checked against the schema."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts
from ticket_create.drafts import (
    ArtifactRef,
    DraftWarning,
    Failure,
    Seed,
    Sprint,
    draft_json,
    get_draft,
    resolve_attempt,
    resolve_unknown_attempts,
    update_draft,
)
from ticket_create.state import StateError, Store, open_store

from . import links_design
from .test_drafts import (
    D0,
    D1,
    DEFS_DOC,
    LATER,
    NOW,
    SHA,
    attempt,
    draft_validator,
    make,
)

DEFS = DEFS_DOC["$defs"]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    with open_store(env) as s:
        yield s


RAW_ATTEMPT = (
    "INSERT {verb} INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
    "started_at{cols}) VALUES (?, ?, 0, 's', 'p', 'a', 'k', 't'{vals})"
)


def raw_attempt(store: Store, draft_id: str = D0, n: int = 1, verb: str = "", **extra: Any) -> None:
    cols = "".join(f", {c}" for c in extra)
    vals = ", ?" * len(extra)
    sql = RAW_ATTEMPT.format(verb=verb, cols=cols, vals=vals)
    store.conn.execute(sql, (draft_id, n, *extra.values()))


def raw_draft(store: Store, draft_id: str, verb: str = "") -> None:
    store.conn.execute(
        f"INSERT {verb} INTO drafts (draft_id, status, origin, created_at, updated_at, site, "  # noqa: S608
        "project) VALUES (?, 'ready', 'headless', 't', 't', 's', 'p')",
        (draft_id,),
    )


# --- R1: REPLACE bypasses -----------------------------------------------------------


@pytest.mark.parametrize("verb", ["OR REPLACE", "OR IGNORE", "OR FAIL", ""])
def test_an_attempt_cannot_be_replaced_by_an_insert(store: Store, verb: str) -> None:
    make(store)
    attempt(store)
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-1", now=LATER)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw_attempt(store, verb=verb)
    row = store.conn.execute("SELECT outcome, ticket_key FROM attempts").fetchone()
    assert row == ("created", "PROJ-1")


def test_replace_into_an_attempt_is_refused(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute(
            "REPLACE INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
            "started_at) VALUES (?, 1, 0, 's', 'p', 'a', 'k', 't')",
            (D0,),
        )
    assert store.conn.execute("SELECT attempt_id FROM attempts").fetchone()[0] != "a"


@pytest.mark.parametrize("verb", ["OR REPLACE", "OR IGNORE"])
def test_a_draft_cannot_be_replaced_and_its_resolved_attempts_survive(
    store: Store, verb: str
) -> None:
    make(store, seed=Seed("Bug", None, None, False, 0))
    attempt(store)
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-1", now=LATER)
    with pytest.raises(sqlite3.IntegrityError):
        raw_draft(store, D0, verb)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert got.seed.type == "Bug"
    assert [a.outcome for a in got.attempts] == ["created"]


def test_replace_into_drafts_is_refused(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "REPLACE INTO drafts (draft_id, status, origin, created_at, updated_at, site, "
            "project) VALUES (?, 'ready', 'headless', 't', 't', 's', 'p')",
            (D0,),
        )
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


# --- R2: insert and update rules ----------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"outcome": "created"},
        {"outcome": "failed"},
        {"outcome": "reused", "ticket_key": "PROJ-1"},
        {"ticket_key": "PROJ-1"},
        {"ended_at": "t"},
    ],
)
def test_an_attempt_can_only_be_inserted_unresolved(store: Store, extra: dict[str, Any]) -> None:
    make(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw_attempt(store, **extra)
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


@pytest.mark.parametrize(
    "assignment",
    [
        "ticket_key = 'PROJ-1'",
        "ended_at = 't'",
        "ticketctl_attempt_id = 'x'",
        "ticket_key = 'PROJ-1', ended_at = 't'",
    ],
)
def test_an_unknown_attempt_cannot_change_while_staying_unknown(
    store: Store, assignment: str
) -> None:
    make(store)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute(f"UPDATE attempts SET {assignment}")  # noqa: S608
    row = store.conn.execute(
        "SELECT outcome, ticket_key, ended_at, ticketctl_attempt_id FROM attempts"
    ).fetchone()
    assert row == ("unknown", None, None, None)


@pytest.mark.parametrize("outcome", ["created", "reused"])
def test_a_created_or_reused_attempt_needs_a_ticket_key(store: Store, outcome: str) -> None:
    make(store)
    attempt(store)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("UPDATE attempts SET outcome = ?, ended_at = 't'", (outcome,))
    assert store.conn.execute("SELECT outcome FROM attempts").fetchone()[0] == "unknown"


def test_a_failed_attempt_resolves_without_a_ticket_key_in_the_database(store: Store) -> None:
    make(store)
    attempt(store)
    store.conn.execute("UPDATE attempts SET outcome = 'failed', ended_at = 't'")
    assert store.conn.execute("SELECT outcome FROM attempts").fetchone()[0] == "failed"


@pytest.mark.parametrize("outcome", ["created", "reused"])
def test_resolving_to_created_or_reused_needs_a_ticket_key(store: Store, outcome: str) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError, match="ticket_key"):
        resolve_attempt(store.conn, D0, 1, outcome, now=LATER)
    assert store.conn.execute("SELECT outcome FROM attempts").fetchone()[0] == "unknown"


def test_resolving_to_failed_takes_no_ticket_key(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError, match="ticket_key"):
        resolve_attempt(store.conn, D0, 1, "failed", ticket_key="PROJ-1", now=LATER)


def test_accept_needs_a_ticket_key(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError):
        resolve_unknown_attempts(store.conn, D0, 0, None, now=LATER)  # type: ignore[arg-type]


# --- R3: unreadable rows ------------------------------------------------------------


def _unreadable(store: Store, sql: str, param: object) -> StateError:
    make(store)
    store.conn.execute(sql, (param,))
    with pytest.raises(StateError) as info:
        get_draft(store.conn, D0)
    assert info.value.exit_code == 1
    assert "SECRETVALUE" not in str(info.value)
    return info.value


@pytest.mark.parametrize(
    "stored",
    [
        '[{"code": "SECRETVALUE", "field": "type", "value": null}]',
        '[{"code": "fixed_field_changed", "field": "SECRETVALUE", "value": null}]',
        '[{"code": "fixed_field_changed", "field": "type", "value": 5}]',
    ],
)
def test_stored_warnings_outside_the_closed_sets_are_unreadable(store: Store, stored: str) -> None:
    _unreadable(store, "UPDATE drafts SET warnings = ?", stored)


@pytest.mark.parametrize(
    "stored",
    [
        '{"code": "SECRETVALUE", "outcome": null, "detail": null}',
        '{"code": "no_report", "outcome": null, "detail": "SECRETVALUE"}',
        '{"code": "no_report", "outcome": "SECRETVALUE", "detail": null}',
    ],
)
def test_a_stored_failure_outside_the_closed_sets_is_unreadable(store: Store, stored: str) -> None:
    _unreadable(store, "UPDATE drafts SET failure = ?", stored)


@pytest.mark.parametrize("sha", ["SECRETVALUE", "A" * 64, "a" * 63])
def test_a_stored_artifact_hash_that_is_not_a_hash_is_unreadable(store: Store, sha: str) -> None:
    _unreadable(store, "UPDATE drafts SET artifact_size = 1, artifact_sha256 = ?", sha)


def test_a_stored_negative_artifact_size_is_unreadable(store: Store) -> None:
    _unreadable(store, "UPDATE drafts SET artifact_sha256 = ?, artifact_size = -1", SHA)


# --- R4: values the draft schema would refuse ---------------------------------------


def test_the_grammars_copied_into_drafts_equal_the_schema() -> None:
    expected = {
        drafts.TICKET_KEY_RE: DEFS["ticket_key"]["pattern"],
        drafts.PARENT_KEY_RE: DEFS["parent_key"]["pattern"],
        drafts.ATTEMPT_ID_RE: DEFS["attempt_id"]["pattern"],
        drafts.TICKETCTL_ATTEMPT_ID_RE: DEFS["ticketctl_attempt_id"]["pattern"],
        drafts.LABEL_RE: DEFS["ticket_labels"]["items"]["pattern"],
        drafts.SPRINT_SELECTOR_RE: DEFS["sprint_selector"]["pattern"],
        drafts.SPRINT_ID_RE: DEFS["sprint_id"]["pattern"],
        drafts.PROJECT_RE: DEFS["project"]["pattern"],
        drafts.SITE_RE: DEFS["site"]["pattern"],
        drafts.REPO_RE: DEFS["repo_id"]["pattern"],
        drafts.ASSIGNEE_RE: DEFS["assignee"]["pattern"],
        drafts.AGENT_ID_RE: DEFS["agent_id"]["pattern"],
        drafts.URL_RE: DEFS["url"]["pattern"],
        drafts.TITLE_RE: DEFS["title"]["pattern"],
        drafts.BODY_MD_RE: DEFS["body_md"]["pattern"],
        drafts.NOTES_RE: DEFS["notes"]["pattern"],
    }
    for copied, pattern in expected.items():
        assert f"^{copied}$" == pattern, copied
    assert f"^{drafts.TYPE_NAME_RE}$" == DEFS["type_name"]["pattern"]
    assert drafts.TICKET_KEY_MAX == DEFS["ticket_key"]["maxLength"]
    assert drafts.TITLE_MAX == DEFS["title"]["maxLength"]
    assert drafts.BODY_MD_MAX == DEFS["body_md"]["maxLength"]
    assert drafts.NOTES_MAX == DEFS["notes"]["maxLength"]
    assert drafts.URL_MAX == DEFS["url"]["maxLength"]
    assert drafts.LABELS_MAX == DEFS["ticket_labels"]["maxItems"]
    assert drafts.WARNINGS_MAX == DEFS["draft"]["properties"]["warnings"]["maxItems"]
    assert drafts.WARNING_VALUE_MAX == 1400
    assert drafts.FIELDS_MAX == DEFS["fields"]["maxProperties"]
    assert drafts.PROJECT_MAX == DEFS["project"]["maxLength"]
    assert not links_design.PENDING_OVERRIDES & set(
        drafts.OVERRIDE_NAMES
    )  # pending can only shrink
    assert not links_design.PENDING_FAILURE_DETAILS & set(drafts.FAILURE_DETAILS)
    assert not links_design.PENDING_STATUSES & set(drafts.STATUSES)
    assert set(drafts.OVERRIDE_NAMES) | links_design.PENDING_OVERRIDES == set(
        DEFS["overrides"]["items"]["enum"]
    )
    assert (
        drafts.OVERRIDES_MAX + len(links_design.PENDING_OVERRIDES) == DEFS["overrides"]["maxItems"]
    )
    assert set(drafts.SESSION_OUTCOMES) == set(DEFS["session_outcome"]["enum"])
    assert set(drafts.WARNING_CODES) <= set(DEFS["warning_code"]["anyOf"][0]["enum"])
    assert set(drafts.FAILURE_CODES) == set(DEFS["failure_code"]["enum"])
    assert set(drafts.FAILURE_DETAILS) | links_design.PENDING_FAILURE_DETAILS == set(
        DEFS["failure_detail"]["enum"]
    )
    assert set(drafts.SPRINT_STEPS) == set(DEFS["sprint_step"]["enum"])
    assert set(drafts.STATUSES) | links_design.PENDING_STATUSES == set(DEFS["status"]["enum"])


def _field_value_max() -> int:
    return DEFS["field_value"]["oneOf"][0]["maxLength"]


REFUSED_CHANGES: list[tuple[str, dict[str, object]]] = [
    ("failure outcome", {"failure": Failure("no_report", "bogus", None)}),
    ("override name", {"overrides": ("bogus",)}),
    ("override duplicate", {"overrides": ("title", "title")}),
    ("overrides too many", {"overrides": tuple(["title"] * 11)}),
    ("label grammar", {"ticket_labels": ("-bad",)}),
    ("label space", {"ticket_labels": ("a b",)}),
    ("label too long", {"ticket_labels": ("a" * 65,)}),
    ("labels too many", {"ticket_labels": tuple(f"l{i}" for i in range(21))}),
    ("created_key lowercase", {"created_key": "proj-1"}),
    ("created_key newline", {"created_key": "PROJ-1\n"}),
    ("created_key empty", {"created_key": ""}),
    ("parent", {"parent": "PROJ-1x"}),
    ("parent too long", {"parent": "P" * 33 + "-1"}),
    ("selector", {"sprint": Sprint("bogus", None, None, None, "none")}),
    ("sprint id", {"sprint": Sprint("open", "x1", None, None, "none")}),
    ("project", {"project": "lower"}),
    ("title too long", {"title": "t" * 256}),
    ("title empty", {"title": ""}),
    ("title tab", {"title": "a\tb"}),
    ("title newline", {"title": "a\nb"}),
    ("title nul", {"title": "a\u0000b"}),
    ("title zero width space", {"title": "a\u200bb"}),
    ("title bidi override", {"title": "a\u202eb"}),
    ("body nul", {"body_md": "a\u0000b"}),
    ("body too long", {"body_md": "b" * 29001}),
    ("notes escape", {"notes": "a\x1bb"}),
    ("notes too long", {"notes": "n" * 4097}),
    ("site empty", {"site": ""}),
    ("site leading dash", {"site": "-x"}),
    ("site space", {"site": "a b"}),
    ("site too long", {"site": "s" * 65}),
    ("site newline", {"site": "main\n"}),
    ("repo empty", {"repo": ""}),
    ("repo no path", {"repo": "github.com"}),
    ("repo uppercase host", {"repo": "GitHub.com/o/r"}),
    ("repo dotdot", {"repo": "github.com/o/.."}),
    ("repo space", {"repo": "github.com/o/a b"}),
    ("repo newline", {"repo": "github.com/o/r\n"}),
    ("type empty", {"type": ""}),
    ("type leading space", {"type": " Story"}),
    ("type trailing space", {"type": "Story "}),
    ("type too long", {"type": "t" * 65}),
    ("type underscore first", {"type": "_Story"}),
    ("type newline", {"type": "Story\n"}),
    ("assignee empty", {"assignee": ""}),
    ("assignee leading dot", {"assignee": ".x"}),
    ("assignee space", {"assignee": "a b"}),
    ("assignee too long", {"assignee": "a" * 129}),
    ("assignee newline", {"assignee": "me\n"}),
    ("agent_id empty", {"agent_id": ""}),
    ("agent_id uppercase", {"agent_id": "ag-ABCDEFGH"}),
    ("agent_id digit 1", {"agent_id": "ag-abcdefg1"}),
    ("agent_id short", {"agent_id": "ag-abcdefg"}),
    ("agent_id newline", {"agent_id": "ag-abcdefgh\n"}),
    ("created_url empty", {"created_url": ""}),
    ("created_url scheme", {"created_url": "ftp://x/y"}),
    ("created_url space", {"created_url": "https://x/y z"}),
    ("created_url bare scheme", {"created_url": "https://"}),
    ("created_url too long", {"created_url": "https://" + "u" * 2041}),
    ("created_url newline", {"created_url": "https://x/y\n"}),
    ("run_token empty", {"run_token": ""}),
    (
        "warnings too many",
        {"warnings": tuple(DraftWarning("fixed_field_changed", "type", "x") for _ in range(21))},
    ),
    (
        "warning value too long",
        {"warnings": (DraftWarning("fixed_field_changed", "type", "x" * 1401),)},
    ),
    ("field bool", {"fields": {"a": True}}),
    ("field null", {"fields": {"a": None}}),
    ("field object", {"fields": {"a": {"b": "c"}}}),
    ("field nan", {"fields": {"a": float("nan")}}),
    ("field inf", {"fields": {"a": float("inf")}}),
    ("field int key", {"fields": {1: "a"}}),
    ("field key collapse", {"fields": {1: "a", "1": "b"}}),
    ("field list of numbers", {"fields": {"a": [1]}}),
    ("field list too long", {"fields": {"a": ["x"] * 51}}),
    ("field string too long", {"fields": {"a": "x" * (_field_value_max() + 1)}}),
    ("fields too many", {"fields": {f"f{i}": "x" for i in range(21)}}),
    ("fields not an object", {"fields": ["a"]}),
    ("labels as a bare string", {"ticket_labels": "abc"}),
    ("overrides as a bare string", {"overrides": "title"}),
]


@pytest.mark.parametrize(
    "changes", [c for _, c in REFUSED_CHANGES], ids=[n for n, _ in REFUSED_CHANGES]
)
def test_a_value_the_draft_schema_would_refuse_is_not_stored(
    store: Store, changes: dict[str, object]
) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, changes, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and got.updated_at == NOW


@pytest.mark.parametrize(
    "seed",
    [
        Seed(parent="bad"),
        Seed(ticket_labels=("-x",)),
        Seed(ticket_labels=tuple(f"l{i}" for i in range(21))),
        Seed(has_seed=True, seed_bytes=2**70),
    ],
)
def test_a_seed_the_schema_would_refuse_is_not_stored(store: Store, seed: Seed) -> None:
    with pytest.raises(ValueError):
        make(store, seed=seed)
    assert get_draft(store.conn, D0) is None


def test_a_project_the_schema_would_refuse_is_not_stored(store: Store) -> None:
    with pytest.raises(ValueError):
        make(store, project="lower")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"attempt_id": "zzz"},
        {"attempt_id": "a" * 23},
        {"attempt_id": "a" * 21 + "\n"},
        {"ticketctl_attempt_id": "-x"},
        {"ticketctl_attempt_id": "a" * 129},
    ],
)
def test_an_attempt_id_the_schema_would_refuse_is_not_stored(
    store: Store, kwargs: dict[str, object]
) -> None:
    make(store)
    with pytest.raises(ValueError):
        attempt(store, D0, **kwargs)
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


def test_a_duplicate_attempt_id_within_a_draft_is_refused(store: Store) -> None:
    make(store)
    make(store, D1)
    first = attempt(store, attempt_id="A" * 22)
    with pytest.raises(ValueError, match="attempt_id"):
        attempt(store, attempt_id="A" * 22)
    attempt(store, D1, attempt_id=first.attempt_id)
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 2


@pytest.mark.parametrize("key", ["proj-1", "PROJ-1\n", "", "P-" + "1" * 200])
def test_a_resolved_ticket_key_must_match_the_grammar(store: Store, key: str) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError):
        resolve_attempt(store.conn, D0, 1, "created", ticket_key=key, now=LATER)
    with pytest.raises(ValueError):
        resolve_unknown_attempts(store.conn, D0, 0, key, now=LATER)
    assert store.conn.execute("SELECT outcome FROM attempts").fetchone()[0] == "unknown"


def test_a_resolved_ticketctl_attempt_id_must_match_the_grammar(store: Store) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError):
        resolve_attempt(
            store.conn, D0, 1, "created", ticket_key="PROJ-1", ticketctl_attempt_id="-x", now=LATER
        )


BAD_INSERTS = [
    {"site": ""},
    {"site": "-x"},
    {"site": "s" * 65},
    {"repo": ""},
    {"repo": "github.com"},
    {"type": ""},
    {"type": "Story "},
    {"run_token": ""},
]


@pytest.mark.parametrize("kwargs", BAD_INSERTS, ids=[str(k) for k in BAD_INSERTS])
def test_an_insert_the_schema_would_refuse_is_not_stored(
    store: Store, kwargs: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        make(store, **kwargs)
    assert get_draft(store.conn, D0) is None


def test_every_accepted_boundary_value_yields_a_draft_that_validates(store: Store) -> None:
    make(store, project="P" * 128, seed=Seed("Story", "PROJ-1", ("a",) * 20, True, 2**40))
    update_draft(
        store.conn,
        D0,
        {
            "title": "t" * 255,
            "body_md": "line\n\tindented " + "b" * 28000,
            "notes": "n" * 4096,
            "site": "s" * 64,
            "repo": "git-lab.example.com:8443/group/sub.group/repo_1",
            "type": "Ünï Story (v2) & co/1+",
            "assignee": "a" + "b" * 127,
            "agent_id": "ag-a2z7a2z7",
            "created_url": "https://" + "u" * 2040,
            "ticket_labels": tuple("a" * 64 for _ in range(20)),
            "overrides": tuple(
                n
                for n in DEFS["overrides"]["items"]["enum"]
                if n not in links_design.PENDING_OVERRIDES
            ),
            "created_key": "P" + "A" * 150 + "-" + "9" * 5,
            "parent": "P" * 32 + "-" + "9" * 12,
            "fields": {
                "s": "x" * _field_value_max(),
                "n": 3,
                "f": 2.5,
                "l": ["a"] * 50,
                "o": [],
                **{f"k{i}": "v" for i in range(15)},
            },
            "warnings": tuple(
                DraftWarning("fixed_field_changed", "ticket_labels", "x" * 1400) for _ in range(20)
            ),
            "failure": Failure("no_report", "lost", "json"),
            "artifact": ArtifactRef(SHA, 2**40),
            "sprint": Sprint("123456789012345678", "1", "n", "b", "done"),
        },
        now=LATER,
    )
    attempt(store, attempt_id="-" * 22, ticketctl_attempt_id="a" + "." * 127)
    resolve_attempt(store.conn, D0, 1, "created", ticket_key="PROJ-12", now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None
    assert list(draft_validator().iter_errors(draft_json(got))) == []


# --- R5: column names ---------------------------------------------------------------


class EvilName(str):
    """Equal to a real column name, but formats as SQL."""

    __slots__ = ()

    def __format__(self, spec: str) -> str:
        return "title = 'pwned', status"


def test_a_str_subclass_cannot_reach_the_sql_through_a_changed_column(store: Store) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, {EvilName("title"): "x"}, now=LATER)
    got = get_draft(store.conn, D0)
    assert got is not None and (got.title, got.status) == (None, "drafting")


def test_a_str_subclass_cannot_reach_the_sql_through_an_expect_column(store: Store) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, {"title": "x"}, expect={EvilName("status"): "drafting"})
    got = get_draft(store.conn, D0)
    assert got is not None and got.title is None


# --- R6: exception types ------------------------------------------------------------


def test_a_deeply_nested_json_value_is_a_value_error() -> None:
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(ValueError):
        drafts._json_text(deep, "x")


@pytest.mark.parametrize("n", [2**70, True, "2", 1.0, 0, -1, None])
def test_resolve_attempt_validates_n_like_a_generation(store: Store, n: object) -> None:
    make(store)
    attempt(store)
    with pytest.raises(ValueError):
        resolve_attempt(store.conn, D0, n, "failed", now=LATER)  # type: ignore[arg-type]


@pytest.mark.parametrize("labels", ["abc", b"abc", 5, ("a", 1)])
def test_a_seed_with_labels_that_are_not_a_list_of_text_is_refused(
    store: Store, labels: Any
) -> None:
    with pytest.raises(ValueError):
        make(store, seed=Seed(ticket_labels=labels))


@pytest.mark.parametrize(
    "changes",
    [
        {"warnings": (DraftWarning(["x"], "type", None),)},  # type: ignore[arg-type]
        {"warnings": (DraftWarning("fixed_field_changed", {"a": 1}, None),)},  # type: ignore[arg-type]
        {"warnings": (DraftWarning("fixed_field_changed", "type", 5),)},  # type: ignore[arg-type]
        {"sprint": Sprint(step=[])},  # type: ignore[arg-type]
        {"sprint": Sprint(selector=5)},  # type: ignore[arg-type]
        {"failure": Failure([], None, None)},  # type: ignore[arg-type]
        {"failure": Failure("no_report", [], None)},  # type: ignore[arg-type]
        {"failure": Failure("no_report", None, [])},  # type: ignore[arg-type]
        {"artifact": ArtifactRef(SHA, 2**70)},
        {"artifact": ArtifactRef(SHA, True)},
        {"artifact": ArtifactRef(["x"], 1)},  # type: ignore[arg-type]
    ],
)
def test_unhashable_or_oversized_values_are_value_errors(
    store: Store, changes: dict[str, object]
) -> None:
    make(store)
    with pytest.raises(ValueError):
        update_draft(store.conn, D0, changes, now=LATER)


# --- R7: one statement --------------------------------------------------------------


def test_insert_attempt_is_a_single_statement(store: Store) -> None:
    make(store)
    seen: list[str] = []
    store.conn.set_trace_callback(seen.append)
    try:
        assert not store.conn.in_transaction
        made = attempt(store)
    finally:
        store.conn.set_trace_callback(None)
    statements = [s for s in seen if not s.startswith("--")]  # "--" lines are trigger bodies
    # (the driver may report the one statement twice around its RETURNING row)
    assert len(set(statements)) == 1 and statements[0].startswith("INSERT INTO attempts")
    assert made.n == 1 and made.key == f"ticket-create:{D0}"


def test_insert_attempt_computes_the_key_of_a_later_generation_in_the_statement(
    store: Store,
) -> None:
    make(store)
    update_draft(store.conn, D0, {"generation": 12}, now=LATER)
    made = attempt(store)
    assert made.key == drafts.dedupe_key(D0, 12)
    assert re.fullmatch(DEFS["dedupe_key"]["pattern"], made.key)


# --- R8: the update trigger names every column --------------------------------------

IMMUTABLE_ATTEMPT_COLUMNS = (
    "draft_id",
    "n",
    "generation",
    "site",
    "project",
    "attempt_id",
    "key",
    "plan_sha256",
    "body_sha256",
    "started_at",
)
MUTABLE_ATTEMPT_COLUMNS = ("outcome", "ticket_key", "ticketctl_attempt_id", "ended_at")


def test_a_new_attempts_column_forces_a_decision_about_the_update_trigger(store: Store) -> None:
    columns = [r[1] for r in store.conn.execute("PRAGMA table_info(attempts)")]
    assert sorted(columns) == sorted(IMMUTABLE_ATTEMPT_COLUMNS + MUTABLE_ATTEMPT_COLUMNS)
    sql = store.conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'attempts_are_append_only_update'"
    ).fetchone()[0]
    for column in IMMUTABLE_ATTEMPT_COLUMNS:
        assert f"NEW.{column} IS NOT OLD.{column}" in sql, column


def test_the_repo_length_limit_is_the_schema_limit_everywhere() -> None:
    import json

    from ticket_create import grammars

    config_path = Path(__file__).parent.parent / "schemas" / "config.json"
    config = json.loads(config_path.read_text())["$defs"]["repo_id"]
    assert drafts.REPO_MAX is grammars.REPO_MAX  # one definition, imported
    assert grammars.REPO_MAX == DEFS["repo_id"]["maxLength"] == 255
    assert config["maxLength"] == 255
