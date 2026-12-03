"""Draft and attempt storage: the record, its seed and warnings, attempts and ``rest_status``.

This is the data layer of the interface's draft record (Draft record and statuses,
Dedupe key and attempts). It stores and reads; it does not decide transitions (the
state machine of T1 to T19 is built on these primitives) and it takes no lease.

Rules every function here follows:

* Values travel as SQL parameters. The only text formatted into a statement is a
  column name taken from a fixed allow-list in this module, never from a caller's
  string.
* The functions never open or end a transaction (``get_draft`` aside, which reads
  its two tables in one snapshot). The caller wraps a transition in
  ``BEGIN IMMEDIATE`` and the conditional helpers (``update_draft`` with ``expect``,
  ``resolve_attempt``) report whether a row matched.
* Stored text round-trips exactly. A string that is not valid Unicode (a lone
  surrogate) cannot be stored as UTF-8 and is refused with ``ValueError`` before
  anything is written. JSON columns are written with ASCII-only escapes.
* ``attempts.ended_at`` is kept: it is set when the ``unknown`` outcome is
  overwritten (a definite answer, or T15's accept) and is never part of the attempt
  object the interface prints.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from .grammars import REPO_MAX, TERM_PLACEMENT
from .state import StateError

DRAFT_ID_RE: Final = r"[0-9a-f]{32}"
GENERATION_MAX: Final = 1000000
SHA256_RE: Final = r"[0-9a-f]{64}"

STATUSES: Final = frozenset(
    {
        "drafting",
        "ready",
        "failed",
        "abandoned",
        "created",
        "sprint_failed",
        "links_failed",
        "unknown",
    }
)
ORIGINS: Final = frozenset({"interactive", "headless"})
DEFINITE_OUTCOMES: Final = frozenset({"created", "reused", "failed"})
SPRINT_STEPS: Final = frozenset({"none", "pending", "done", "failed"})
LINK_STEPS: Final = frozenset({"none", "pending", "done", "failed"})
LINK_DIRECTIONS: Final = frozenset({"inward", "outward"})
LINKS_MAX: Final = 5
WARNING_CODES: Final = frozenset({"fixed_field_changed"})
WARNING_FIELDS: Final = frozenset({"type", "parent", "ticket_labels"})
FAILURE_CODES: Final = frozenset(
    {
        "artifact_missing",
        "artifact_invalid",
        "implicit_done",
        "needs_human",
        "outcome",
        "no_report",
        "launch_failed",
    }
)
FAILURE_DETAILS: Final = frozenset(
    {"frozen_file", "json", "schema", "draft_id", "run_token", "field", "link"}
)
SESSION_OUTCOMES: Final = frozenset(
    {
        "done",
        "blocked",
        "needs-input",
        "failed",
        "exited-unreported",
        "killed",
        "timeout",
        "lost",
        "not-started",
        "vetoed",
        "escalated",
    }
)
OVERRIDE_NAMES: Final = frozenset(
    {
        "title",
        "body",
        "type",
        "project",
        "site",
        "parent",
        "assignee",
        "labels",
        "sprint",
        "fields",
        "links",
    }
)

# Grammars of schemas/defs.json that a stored value must meet, copied without the
# anchors (matched with fullmatch). A test compares each with the schema.
TICKET_KEY_RE: Final = r"[A-Z][A-Z0-9_]*-[0-9]+"
PARENT_KEY_RE: Final = r"[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}"
ATTEMPT_ID_RE: Final = r"[A-Za-z0-9_-]{22}"
TICKETCTL_ATTEMPT_ID_RE: Final = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"
LABEL_RE: Final = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}"
SPRINT_SELECTOR_RE: Final = r"(?:open|next|[0-9]{1,18})"
SPRINT_ID_RE: Final = r"[0-9]{1,18}"
LINK_OTHER_RE: Final = PARENT_KEY_RE
PROJECT_RE: Final = r"[A-Z][A-Z0-9_]*"
SITE_RE: Final = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
REPO_RE: Final = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?(?:/(?![.][.]?(?:/|$))[A-Za-z0-9._-]+)+"  # noqa: E501
ASSIGNEE_RE: Final = r"(?:me|none|[A-Za-z0-9][A-Za-z0-9:_.-]{0,127})"
AGENT_ID_RE: Final = r"ag-[a-z2-7]{8}"
# Python's \s also matches \x1c-\x1f and \x85, which ECMA's does not: such a url is refused.
URL_RE: Final = r"https?://[^\s]+"
TITLE_RE: Final = r"[^\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffc\u0009\u000a]+"  # noqa: E501
BODY_MD_RE: Final = r"[^\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffc]*"  # noqa: E501
NOTES_RE: Final = BODY_MD_RE
# type_name: a letter or digit of any script is [^\W_] (Python's re, as in the schema).
TYPE_NAME_RE: Final = r"(?:[^\W_]|[^\W_](?:[^\W_]|[ _.()&/+-]){0,62}(?:[^\W_]|[_.()&/+-]))"
URL_MAX: Final = 2048
BODY_MD_MAX: Final = 29000
NOTES_MAX: Final = 4096
TICKET_KEY_MAX: Final = 160
PROJECT_MAX: Final = 128
TITLE_MAX: Final = 255
LABELS_MAX: Final = 20
OVERRIDES_MAX: Final = 11
WARNINGS_MAX: Final = 20
WARNING_VALUE_MAX: Final = 1400
FIELDS_MAX: Final = 20
FIELD_STRING_MAX: Final = 8192
FIELD_LIST_MAX: Final = 50
INT64_MAX: Final = 2**63 - 1

# Columns update_draft may write, by kind. Everything else (draft_id, created_at,
# seed) is written once with the row and never through update_draft.
_TEXT_COLUMNS: Final = frozenset(
    {
        "status",
        "origin",
        "site",
        "project",
        "repo",
        "type",
        "title",
        "body_md",
        "parent",
        "assignee",
        "notes",
        "agent_id",
        "run_token",
        "created_key",
        "created_url",
    }
)
_NOT_NULL_TEXT: Final = frozenset({"status", "origin", "site", "project"})
_JSON_COLUMNS: Final = frozenset(
    {"ticket_labels", "fields", "overrides", "warnings", "sprint", "links"}
)
_WRITABLE: Final = _TEXT_COLUMNS | _JSON_COLUMNS | {"generation", "artifact", "failure"}
# Columns a caller can test in ``expect``.
_CONDITIONAL: Final = _TEXT_COLUMNS | {"generation"}
# The only column text that reaches SQL: the dict's own value, never the caller's object
# (a str subclass can format as anything).
_COLUMN_SQL: Final = {name: str(name) for name in _WRITABLE}
_CONDITIONAL_SQL: Final = {name: str(name) for name in _CONDITIONAL}

_ATTEMPT_COLUMNS: Final = (
    "n, generation, key, site, project, plan_sha256, body_sha256, started_at, outcome, "
    "attempt_id, ticketctl_attempt_id, ticket_key"
)
_DRAFT_COLUMNS: Final = (
    "draft_id, status, origin, created_at, updated_at, site, project, repo, type, title, "
    "body_md, parent, assignee, ticket_labels, fields, notes, overrides, seed, warnings, "
    "agent_id, run_token, artifact_sha256, artifact_size, failure, generation, created_key, "
    "created_url, sprint, links"
)


@dataclass(frozen=True)
class Seed:
    """What ``draft`` was given. The idea text is never stored, only its size."""

    type: str | None = None
    parent: str | None = None
    ticket_labels: tuple[str, ...] | None = None
    has_seed: bool = False
    seed_bytes: int = 0
    placement: str = "here"
    term_placement: str | None = None


@dataclass(frozen=True)
class DraftWarning:
    """A draft-time warning; ``value`` is model-written text, stored whole."""

    code: str
    field: str
    value: str | None


@dataclass(frozen=True)
class Sprint:
    selector: str | None = None
    id: str | None = None
    name: str | None = None
    board: str | None = None
    step: str = "none"


@dataclass(frozen=True)
class Link:
    """One link of a draft: ``direction`` is relative to the new ticket; ``step`` as a sprint's."""

    type: str
    direction: str
    other: str
    step: str = "none"


def same_link(a: Link, b: Link) -> bool:
    """Two links are the same when direction and other key are equal and the types are equal
    compared case-insensitively (the step is not part of the content)."""
    return (
        a.direction == b.direction and a.other == b.other and a.type.casefold() == b.type.casefold()
    )


def link_aggregate(links: Sequence[Link]) -> str:
    """The draft's ``link_step`` word: ``none``, ``pending``, ``failed`` or ``done`` (as the
    sprint's step, over all links: any ``failed`` wins, then any ``pending``)."""
    steps = {link.step for link in links}
    if not steps or steps == {"none"}:
        return "none"
    if "failed" in steps:
        return "failed"
    if "pending" in steps:
        return "pending"
    return "done" if steps == {"done"} else "pending"


@dataclass(frozen=True)
class Failure:
    code: str
    outcome: str | None
    detail: str | None = None


@dataclass(frozen=True)
class ArtifactRef:
    sha256: str
    size: int


@dataclass(frozen=True)
class Attempt:
    n: int
    generation: int
    key: str
    site: str
    project: str
    plan_sha256: str
    body_sha256: str
    started_at: str
    outcome: str
    attempt_id: str
    ticketctl_attempt_id: str | None
    ticket_key: str | None


@dataclass(frozen=True)
class Draft:
    """A stored draft. ``run_token`` is kept here for the lease checks and never printed."""

    draft_id: str
    status: str
    origin: str
    created_at: str
    updated_at: str
    site: str
    project: str
    repo: str | None
    type: str | None
    title: str | None
    body_md: str | None
    parent: str | None
    assignee: str | None
    ticket_labels: tuple[str, ...]
    fields: dict[str, Any]
    notes: str | None
    overrides: tuple[str, ...]
    seed: Seed
    warnings: tuple[DraftWarning, ...]
    agent_id: str | None
    run_token: str | None
    artifact: ArtifactRef | None
    failure: Failure | None
    generation: int
    created_key: str | None
    created_url: str | None
    sprint: Sprint
    attempts: tuple[Attempt, ...]
    links: tuple[Link, ...] = ()


def utc_now() -> str:
    """A timestamp in the interface's ``ts`` form: ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` (UTC)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- validation ------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_draft_id(draft_id: object) -> str:
    if not isinstance(draft_id, str) or not re.fullmatch(DRAFT_ID_RE, draft_id):
        raise ValueError("a draft id is 32 lowercase hex characters")
    return draft_id


def _check_generation(generation: object) -> int:
    if not _is_int(generation) or not 0 <= generation <= GENERATION_MAX:  # type: ignore[operator]
        raise ValueError(f"a generation is an integer from 0 to {GENERATION_MAX}")
    return generation  # type: ignore[return-value]


def _check_text(value: object, name: str, *, nullable: bool = True) -> str | None:
    if value is None:
        if nullable:
            return None
        raise ValueError(f"{name} is never null")
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{name} is not valid Unicode text") from None
    return value


def _check_sha(value: object, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(SHA256_RE, value):
        raise ValueError(f"{name} is 64 lowercase hex characters")
    return value


def _check_pattern(
    value: object, regex: str, name: str, *, nullable: bool = True, max_len: int | None = None
) -> str | None:
    """Text that fully matches ``regex`` (and is at most ``max_len`` long), or ``None``."""
    text = _check_text(value, name, nullable=nullable)
    if text is None:
        return None
    if (max_len is not None and len(text) > max_len) or not re.fullmatch(regex, text):
        raise ValueError(f"{name} does not match its grammar")
    return text


PLACEMENTS: Final = ("here", "window")


def _placement_ok(placement: object, term_placement: object) -> bool:
    """``here`` or ``window``; a term placement is a name (flag grammar), for a window only."""
    if not isinstance(placement, str) or placement not in PLACEMENTS:
        return False
    if term_placement is None:
        return True
    return (
        placement == "window"
        and isinstance(term_placement, str)
        and re.fullmatch(TERM_PLACEMENT, term_placement) is not None
    )


def _check_placement(placement: object, term_placement: object, name: str) -> None:
    if not _placement_ok(placement, term_placement):
        raise ValueError(f"{name}.placement is here or window, and a term placement needs window")


def _check_ticket_key(value: object, name: str, *, nullable: bool = True) -> str | None:
    return _check_pattern(value, TICKET_KEY_RE, name, nullable=nullable, max_len=TICKET_KEY_MAX)


def _check_int(value: object, name: str, *, low: int = 0, high: int = INT64_MAX) -> int:
    if not _is_int(value) or not low <= value <= high:  # type: ignore[operator]
        raise ValueError(f"{name} is an integer from {low} to {high}")
    return value  # type: ignore[return-value]


def _check_labels(value: object, name: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} is a list of text")
    if len(value) > LABELS_MAX:
        raise ValueError(f"{name} holds at most {LABELS_MAX} labels")
    for item in value:
        _check_pattern(item, LABEL_RE, name, nullable=False)
    return list(value)


def _check_overrides(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("overrides is a list of names")
    if len(value) > OVERRIDES_MAX:
        raise ValueError("overrides holds too many names")
    for item in value:
        if not isinstance(item, str) or item not in OVERRIDE_NAMES:
            raise ValueError("an override names one of the closed list")
    if len(set(value)) != len(value):
        raise ValueError("overrides holds a name twice")
    return list(value)


def _check_field_text(value: object, name: str) -> str:
    text = _check_text(value, name, nullable=False)
    if text is not None and len(text) > FIELD_STRING_MAX:
        raise ValueError(f"{name} is at most {FIELD_STRING_MAX} characters")
    return str(text)


def _check_fields(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("fields is an object")
    if len(value) > FIELDS_MAX:
        raise ValueError(f"fields holds at most {FIELDS_MAX} entries")
    out: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("a field name is text")
        _check_text(key, "field name", nullable=False)
        if isinstance(item, str):
            _check_field_text(item, "field value")
        elif _is_int(item):
            pass
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("a field value is a finite number")
        elif isinstance(item, (list, tuple)):
            if len(item) > FIELD_LIST_MAX:
                raise ValueError(f"a field list holds at most {FIELD_LIST_MAX} strings")
            for part in item:
                _check_field_text(part, "field value")
            item = list(item)
        else:
            raise ValueError("a field value is text, a number or a list of text")
        out[key] = item
    return out


def _json_text(value: object, name: str) -> str:
    """JSON text for a column: ASCII-only escapes, so any text inside round-trips."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (UnicodeEncodeError, TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError(f"{name} cannot be stored as JSON text") from None


def dedupe_key(draft_id: str, generation: int) -> str:
    """``ticket-create:<draft_id>`` for generation 0, ``ticket-create:<draft_id>:<g>`` after.

    Built from the draft id and the generation only, so it never holds title or type text.
    """
    _check_draft_id(draft_id)
    _check_generation(generation)
    base = f"ticket-create:{draft_id}"
    return base if generation == 0 else f"{base}:{generation}"


def _seed_to_json(seed: Seed) -> dict[str, Any]:
    labels = None if seed.ticket_labels is None else list(seed.ticket_labels)
    return {
        "type": seed.type,
        "parent": seed.parent,
        "ticket_labels": labels,
        "has_seed": seed.has_seed,
        "seed_bytes": seed.seed_bytes,
        "placement": seed.placement,
        "term_placement": seed.term_placement,
    }


def _check_seed(seed: Seed) -> None:
    _check_text(seed.type, "seed.type")
    _check_pattern(seed.parent, PARENT_KEY_RE, "seed.parent")
    if seed.ticket_labels is not None:
        _check_labels(seed.ticket_labels, "seed.ticket_labels")
    if not isinstance(seed.has_seed, bool):
        raise ValueError("seed.has_seed must be a boolean")
    _check_int(seed.seed_bytes, "seed.seed_bytes")
    _check_placement(seed.placement, seed.term_placement, "seed")


def _in_set(value: object, allowed: frozenset[str]) -> bool:
    """Membership that never hashes a non-text value (a list would raise TypeError)."""
    return isinstance(value, str) and value in allowed


def _warning_to_json(warning: DraftWarning) -> dict[str, Any]:
    if not _in_set(warning.code, WARNING_CODES):
        raise ValueError("unknown draft warning code")
    if not _in_set(warning.field, WARNING_FIELDS):
        raise ValueError("a draft warning names type, parent or ticket_labels")
    value = _check_text(warning.value, "warning value")
    if value is not None and len(value) > WARNING_VALUE_MAX:
        raise ValueError(f"a warning value is at most {WARNING_VALUE_MAX} characters")
    return {"code": warning.code, "field": warning.field, "value": warning.value}


def _sprint_to_json(sprint: Sprint) -> dict[str, Any]:
    if not _in_set(sprint.step, SPRINT_STEPS):
        raise ValueError("unknown sprint step")
    _check_pattern(sprint.selector, SPRINT_SELECTOR_RE, "sprint.selector")
    _check_pattern(sprint.id, SPRINT_ID_RE, "sprint.id")
    _check_text(sprint.name, "sprint.name")
    _check_text(sprint.board, "sprint.board")
    return {
        "selector": sprint.selector,
        "id": sprint.id,
        "name": sprint.name,
        "board": sprint.board,
        "step": sprint.step,
    }


def _check_links(value: object) -> list[Link]:
    """The links of a draft: at most 5, each of the closed grammars, none twice."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("links is a list")
    if len(value) > LINKS_MAX:
        raise ValueError(f"a draft holds at most {LINKS_MAX} links")
    out: list[Link] = []
    for item in value:
        link = _as(Link, item)
        _check_pattern(link.type, TYPE_NAME_RE, "link.type", nullable=False, max_len=64)
        if not _in_set(link.direction, LINK_DIRECTIONS):
            raise ValueError("a link direction is inward or outward")
        _check_pattern(link.other, LINK_OTHER_RE, "link.other", nullable=False)
        if not _in_set(link.step, LINK_STEPS):
            raise ValueError("unknown link step")
        if any(same_link(link, seen) for seen in out):
            raise ValueError("a draft holds no link twice")
        out.append(link)
    return out


def _links_to_json(links: object) -> list[dict[str, Any]]:
    return [
        {"type": link.type, "direction": link.direction, "other": link.other, "step": link.step}
        for link in _check_links(links)
    ]


def _failure_to_json(failure: Failure) -> dict[str, Any]:
    if not _in_set(failure.code, FAILURE_CODES):
        raise ValueError("unknown failure code")
    if failure.detail is not None and not _in_set(failure.detail, FAILURE_DETAILS):
        raise ValueError("unknown failure detail")
    if failure.outcome is not None and not _in_set(failure.outcome, SESSION_OUTCOMES):
        raise ValueError("unknown failure outcome")
    return {"code": failure.code, "outcome": failure.outcome, "detail": failure.detail}


# --- reading ---------------------------------------------------------------------


def _unreadable(what: str) -> StateError:
    return StateError("internal", 1, f"state.db holds a draft with an unreadable {what}")


def _loads(text: object, what: str) -> Any:
    if not isinstance(text, str):
        raise _unreadable(what)
    try:
        return json.loads(text)
    except ValueError:
        raise _unreadable(what) from None


def _str_or_none(value: object, what: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise _unreadable(what)
    return value


def _str_list(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _unreadable(what)
    return tuple(value)


def _object(text: object, what: str, allowed: frozenset[str]) -> dict[str, Any]:
    value = _loads(text, what)
    if not isinstance(value, dict) or not set(value) <= allowed:
        raise _unreadable(what)
    return value


_SEED_KEYS: Final = frozenset(
    {"type", "parent", "ticket_labels", "has_seed", "seed_bytes", "placement", "term_placement"}
)
_SPRINT_KEYS: Final = frozenset({"selector", "id", "name", "board", "step"})
_WARNING_KEYS: Final = frozenset({"code", "field", "value"})
_LINK_KEYS: Final = frozenset({"type", "direction", "other", "step"})
_FAILURE_KEYS: Final = frozenset({"code", "outcome", "detail"})


def _parse_seed(text: object) -> Seed:
    raw = _object(text, "seed", _SEED_KEYS)
    labels = raw.get("ticket_labels")
    has_seed = raw.get("has_seed", False)
    seed_bytes = raw.get("seed_bytes", 0)
    if not isinstance(has_seed, bool) or not _is_int(seed_bytes) or seed_bytes < 0:
        raise _unreadable("seed")
    placement = raw.get("placement", "here")  # a seed stored before placement existed
    term_placement = _str_or_none(raw.get("term_placement"), "seed")
    if not _placement_ok(placement, term_placement):
        raise _unreadable("seed")
    return Seed(
        type=_str_or_none(raw.get("type"), "seed"),
        parent=_str_or_none(raw.get("parent"), "seed"),
        ticket_labels=None if labels is None else _str_list(labels, "seed"),
        has_seed=has_seed,
        seed_bytes=seed_bytes,
        placement=placement,
        term_placement=term_placement,
    )


def _parse_sprint(text: object) -> Sprint:
    raw = _object(text, "sprint", _SPRINT_KEYS)
    step = raw.get("step", "none")
    if step not in SPRINT_STEPS:
        raise _unreadable("sprint")
    return Sprint(
        selector=_str_or_none(raw.get("selector"), "sprint"),
        id=_str_or_none(raw.get("id"), "sprint"),
        name=_str_or_none(raw.get("name"), "sprint"),
        board=_str_or_none(raw.get("board"), "sprint"),
        step=step,
    )


def _parse_links(text: object) -> tuple[Link, ...]:
    raw = _loads(text, "links")
    if not isinstance(raw, list):
        raise _unreadable("links")
    out: list[Link] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != _LINK_KEYS:
            raise _unreadable("links")
        if not all(isinstance(item[k], str) for k in _LINK_KEYS):
            raise _unreadable("links")
        out.append(Link(item["type"], item["direction"], item["other"], item["step"]))
    try:
        _check_links(out)
    except ValueError:
        raise _unreadable("links") from None
    return tuple(out)


def _parse_warnings(text: object) -> tuple[DraftWarning, ...]:
    raw = _loads(text, "warnings")
    if not isinstance(raw, list):
        raise _unreadable("warnings")
    out: list[DraftWarning] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != _WARNING_KEYS:
            raise _unreadable("warnings")
        code, field = item["code"], item["field"]
        if not _in_set(code, WARNING_CODES) or not _in_set(field, WARNING_FIELDS):
            raise _unreadable("warnings")
        out.append(DraftWarning(code, field, _str_or_none(item["value"], "warnings")))
    return tuple(out)


def _parse_failure(text: object) -> Failure | None:
    if text is None:
        return None
    raw = _object(text, "failure", _FAILURE_KEYS)
    code = raw.get("code")
    outcome = raw.get("outcome")
    detail = raw.get("detail")
    if (
        not _in_set(code, FAILURE_CODES)
        or (outcome is not None and not _in_set(outcome, SESSION_OUTCOMES))
        or (detail is not None and not _in_set(detail, FAILURE_DETAILS))
    ):
        raise _unreadable("failure")
    return Failure(code=str(code), outcome=outcome, detail=detail)


def _parse_artifact(sha: object, size: object) -> ArtifactRef | None:
    if sha is None and size is None:
        return None
    if (
        not isinstance(sha, str)
        or not re.fullmatch(SHA256_RE, sha)
        or not _is_int(size)
        or not 0 <= size <= INT64_MAX  # type: ignore[operator]
    ):
        raise _unreadable("artifact")
    return ArtifactRef(sha, size)  # type: ignore[arg-type]


def _parse_fields(text: object) -> dict[str, Any]:
    value = _loads(text, "fields")
    if not isinstance(value, dict):
        raise _unreadable("fields")
    return value


def _attempt_from_row(row: Sequence[Any]) -> Attempt:
    return Attempt(*row)


@contextmanager
def _snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Read in one snapshot: join the caller's transaction, or open and end a read one."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def get_draft(conn: sqlite3.Connection, draft_id: str) -> Draft | None:
    """The stored draft with its attempts in order of ``n``, or ``None``."""
    with _snapshot(conn):
        row = conn.execute(
            f"SELECT {_DRAFT_COLUMNS} FROM drafts WHERE draft_id = ?",  # noqa: S608
            (draft_id,),
        ).fetchone()
        if row is None:
            return None
        attempts = conn.execute(
            f"SELECT {_ATTEMPT_COLUMNS} FROM attempts WHERE draft_id = ? ORDER BY n",  # noqa: S608
            (draft_id,),
        ).fetchall()
    (
        did,
        status,
        origin,
        created_at,
        updated_at,
        site,
        project,
        repo,
        type_,
        title,
        body_md,
        parent,
        assignee,
        labels,
        fields,
        notes,
        overrides,
        seed,
        warnings,
        agent_id,
        run_token,
        artifact_sha,
        artifact_size,
        failure,
        generation,
        created_key,
        created_url,
        sprint,
        links,
    ) = row
    return Draft(
        draft_id=did,
        status=status,
        origin=origin,
        created_at=created_at,
        updated_at=updated_at,
        site=site,
        project=project,
        repo=repo,
        type=type_,
        title=title,
        body_md=body_md,
        parent=parent,
        assignee=assignee,
        ticket_labels=_str_list(_loads(labels, "ticket_labels"), "ticket_labels"),
        fields=_parse_fields(fields),
        notes=notes,
        overrides=_str_list(_loads(overrides, "overrides"), "overrides"),
        seed=_parse_seed(seed),
        warnings=_parse_warnings(warnings),
        agent_id=agent_id,
        run_token=run_token,
        artifact=_parse_artifact(artifact_sha, artifact_size),
        failure=_parse_failure(failure),
        generation=generation,
        created_key=created_key,
        created_url=created_url,
        sprint=_parse_sprint(sprint),
        attempts=tuple(_attempt_from_row(a) for a in attempts),
        links=_parse_links(links),
    )


def draft_ids(conn: sqlite3.Connection) -> list[str]:
    """Every stored draft id, for prefix resolution."""
    return [r[0] for r in conn.execute("SELECT draft_id FROM drafts ORDER BY draft_id")]


def draft_ids_newest(
    conn: sqlite3.Connection, *, statuses: Collection[str] | None = None, origin: str | None = None
) -> list[str]:
    """Draft ids, newest first (``created_at``, then id), of the stored ``statuses`` and ``origin``.

    ``None`` means no filter. Only the placeholders are formatted into the statement; every
    value is a parameter, and each status and the origin is checked against the closed sets.
    """
    clauses: list[str] = []
    params: list[object] = []
    if statuses is not None:
        wanted = sorted(statuses)
        if not set(wanted) <= STATUSES:
            raise ValueError("unknown status")
        if not wanted:
            return []
        clauses.append(f"status IN ({', '.join('?' * len(wanted))})")
        params.extend(wanted)
    if origin is not None:
        if origin not in ORIGINS:
            raise ValueError("origin is interactive or headless")
        clauses.append("origin = ?")
        params.append(origin)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT draft_id FROM drafts{where} ORDER BY created_at DESC, draft_id DESC"  # noqa: S608
    return [r[0] for r in conn.execute(sql, params)]


# --- writing ---------------------------------------------------------------------


def insert_draft(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    origin: str,
    site: str,
    project: str,
    run_token: str | None,
    repo: str | None = None,
    type: str | None = None,
    seed: Seed | None = None,
    status: str = "drafting",
    now: str | None = None,
) -> Draft:
    """Write a new row (the storage half of T1) and return it.

    The seed is written here and never changed afterwards; the database refuses a
    later change. Every other field starts at its documented default (null until
    set, or the never-null empty value).
    """
    _check_draft_id(draft_id)
    if origin not in ORIGINS:
        raise ValueError("origin is interactive or headless")
    if status not in STATUSES:
        raise ValueError("unknown status")
    _check_text_column("site", site, nullable=False)
    _check_pattern(project, PROJECT_RE, "project", nullable=False, max_len=PROJECT_MAX)
    _check_text_column("repo", repo)
    _check_text_column("type", type)
    _check_text_column("run_token", run_token)
    the_seed = Seed() if seed is None else seed
    _check_seed(the_seed)
    stamp = utc_now() if now is None else now
    conn.execute(
        "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, "
        "repo, type, run_token, seed, sprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            draft_id,
            status,
            origin,
            stamp,
            stamp,
            site,
            project,
            repo,
            type,
            run_token,
            _json_text(_seed_to_json(the_seed), "seed"),
            _json_text(_sprint_to_json(Sprint()), "sprint"),
        ),
    )
    made = get_draft(conn, draft_id)
    if made is None:  # pragma: no cover - the insert just succeeded
        raise _unreadable("row")
    return made


_TEXT_GRAMMARS: Final = {
    "site": (SITE_RE, None),
    "repo": (REPO_RE, REPO_MAX),
    "type": (TYPE_NAME_RE, None),
    "assignee": (ASSIGNEE_RE, None),
    "agent_id": (AGENT_ID_RE, None),
    "created_url": (URL_RE, URL_MAX),
    "title": (TITLE_RE, TITLE_MAX),
    "body_md": (BODY_MD_RE, BODY_MD_MAX),
    "notes": (NOTES_RE, NOTES_MAX),
}


def _check_text_column(column: str, value: object, *, nullable: bool = True) -> str | None:
    """Text for a pattern-typed column, or ``None`` where the schema allows null."""
    if column == "run_token":  # never in the draft json: only has to be a usable token
        text = _check_text(value, column, nullable=nullable)
        if text == "":
            raise ValueError("run_token is not empty")
        return text
    regex, max_len = _TEXT_GRAMMARS[column]
    return _check_pattern(value, regex, column, nullable=nullable, max_len=max_len)


def _column_value(column: str, value: object) -> object:
    """The parameter to bind for ``column``, validated; JSON columns become JSON text."""
    if column in _TEXT_COLUMNS:
        if column in _TEXT_GRAMMARS or column == "run_token":
            return _check_text_column(column, value, nullable=column not in _NOT_NULL_TEXT)
        text = _check_text(value, column, nullable=column not in _NOT_NULL_TEXT)
        if column == "status" and text not in STATUSES:
            raise ValueError("unknown status")
        if column == "origin" and text not in ORIGINS:
            raise ValueError("origin is interactive or headless")
        if column == "project":
            return _check_pattern(text, PROJECT_RE, column, nullable=False, max_len=PROJECT_MAX)
        if column == "created_key":
            return _check_ticket_key(text, column)
        if column == "parent":
            return _check_pattern(text, PARENT_KEY_RE, column)
        return text
    if column == "generation":
        return _check_generation(value)
    if column == "ticket_labels":
        return _json_text(_check_labels(value, column), column)
    if column == "overrides":
        return _json_text(_check_overrides(value), column)
    if column == "fields":
        return _json_text(_check_fields(value), column)
    if column == "warnings":
        if not isinstance(value, (list, tuple)):
            raise ValueError("warnings is a list")
        if len(value) > WARNINGS_MAX:
            raise ValueError(f"warnings holds at most {WARNINGS_MAX} entries")
        return _json_text([_warning_to_json(_as(DraftWarning, w)) for w in value], column)
    if column == "sprint":
        return _json_text(_sprint_to_json(_as(Sprint, value)), column)
    if column == "links":
        return _json_text(_links_to_json(value), column)
    raise AssertionError(column)  # pragma: no cover


def _as[T](kind: type[T], value: object) -> T:
    if not isinstance(value, kind):
        raise ValueError(f"expected a {kind.__name__}")
    return value


def update_draft(
    conn: sqlite3.Connection,
    draft_id: str,
    changes: Mapping[str, object],
    *,
    expect: Mapping[str, object] | None = None,
    now: str | None = None,
) -> bool:
    """Set ``changes`` on the draft only if every ``expect`` column holds; True when a row matched.

    ``updated_at`` is set to ``now`` in the same statement. ``expect`` maps a text
    column or ``generation`` to the value it must have now (``None`` tests for
    null), which is how a transition checks its status or the run token or lease
    token it was granted. Column names come from this module's allow-lists; a name
    outside them (``seed``, ``draft_id``, ``created_at`` included) raises
    ``ValueError`` before any statement runs. The caller owns the transaction.
    """
    if not changes:
        raise ValueError("update_draft needs at least one change")
    sets: list[str] = ["updated_at = ?"]
    params: list[object] = [utc_now() if now is None else now]
    for given, value in changes.items():
        if type(given) is not str or given not in _COLUMN_SQL:
            raise ValueError(f"{given!r} cannot be changed")
        column = _COLUMN_SQL[given]
        if column == "artifact":
            ref = None if value is None else _as(ArtifactRef, value)
            if ref is not None:
                _check_sha(ref.sha256, "artifact sha256")
                _check_int(ref.size, "artifact size")
            sets += ["artifact_sha256 = ?", "artifact_size = ?"]
            params += [None, None] if ref is None else [ref.sha256, ref.size]
        elif column == "failure":
            sets.append("failure = ?")
            params.append(
                None
                if value is None
                else _json_text(_failure_to_json(_as(Failure, value)), "failure")
            )
        else:
            sets.append(f"{column} = ?")
            params.append(_column_value(column, value))
    where = ["draft_id = ?"]
    params.append(_check_draft_id(draft_id))
    for given, value in (expect or {}).items():
        if type(given) is not str or given not in _CONDITIONAL_SQL:
            raise ValueError(f"{given!r} cannot be tested")
        column = _CONDITIONAL_SQL[given]
        where.append(f"{column} IS ?")
        params.append(None if value is None else _expected(column, value))
    cursor = conn.execute(
        f"UPDATE drafts SET {', '.join(sets)} WHERE {' AND '.join(where)}",  # noqa: S608
        params,
    )
    return cursor.rowcount == 1


def _expected(column: str, value: object) -> object:
    if column == "generation":
        return _check_generation(value)
    return _check_text(value, column)


def delete_draft(conn: sqlite3.Connection, draft_id: str) -> bool:
    """Delete the row; its attempts go with it (the only way an attempt is deleted)."""
    return conn.execute("DELETE FROM drafts WHERE draft_id = ?", (draft_id,)).rowcount == 1


def insert_attempt(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    plan_sha256: str,
    body_sha256: str,
    attempt_id: str | None = None,
    ticketctl_attempt_id: str | None = None,
    now: str | None = None,
) -> Attempt:
    """Append an attempt with outcome ``unknown`` for the draft's current generation.

    One ``INSERT ... SELECT`` statement does it all, so it is atomic even in
    autocommit: the key, generation, site and project are read from the draft row
    (so under T10 the row is updated first, in the same transaction) and ``n`` is
    one more than the highest of the draft. ``attempt_id`` is ticket-create's own
    128 random bits in URL-safe base64 unless the caller supplies one to pair audit
    records; a second attempt of one draft never reuses an id.
    """
    _check_draft_id(draft_id)
    _check_sha(plan_sha256, "plan_sha256")
    _check_sha(body_sha256, "body_sha256")
    _check_pattern(ticketctl_attempt_id, TICKETCTL_ATTEMPT_ID_RE, "ticketctl_attempt_id")
    new_id = secrets.token_urlsafe(16) if attempt_id is None else attempt_id
    _check_pattern(new_id, ATTEMPT_ID_RE, "attempt_id", nullable=False)
    cursor = conn.execute(
        "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
        "ticketctl_attempt_id, key, plan_sha256, body_sha256, outcome, started_at) "
        "SELECT d.draft_id, "
        "(SELECT COALESCE(MAX(a.n), 0) + 1 FROM attempts a WHERE a.draft_id = d.draft_id), "
        "d.generation, d.site, d.project, ?, ?, "
        "'ticket-create:' || d.draft_id || "
        "CASE WHEN d.generation = 0 THEN '' ELSE ':' || d.generation END, "
        "?, ?, 'unknown', ? "
        "FROM drafts d WHERE d.draft_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM attempts a WHERE a.draft_id = d.draft_id AND a.attempt_id = ?) "
        f"RETURNING {_ATTEMPT_COLUMNS}",  # noqa: S608
        (
            new_id,
            ticketctl_attempt_id,
            plan_sha256,
            body_sha256,
            utc_now() if now is None else now,
            draft_id,
            new_id,
        ),
    )
    created = cursor.fetchone()
    cursor.close()
    if created is None:
        exists = conn.execute("SELECT 1 FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        raise ValueError("no such draft" if exists is None else "attempt_id is already used")
    return _attempt_from_row(created)


def resolve_attempt(
    conn: sqlite3.Connection,
    draft_id: str,
    n: int,
    outcome: str,
    *,
    ticket_key: str | None = None,
    ticketctl_attempt_id: str | None = None,
    now: str | None = None,
) -> bool:
    """Overwrite the ``unknown`` outcome of attempt ``n`` once; False when it is not unknown.

    This is the single change an attempt row may undergo. ``ended_at`` records when.
    ``created`` and ``reused`` need a ticket key; ``failed`` takes none.
    """
    _check_int(n, "n", low=1, high=GENERATION_MAX)
    if not _in_set(outcome, DEFINITE_OUTCOMES):
        raise ValueError("an attempt resolves to created, reused or failed")
    _check_ticket_key(ticket_key, "ticket_key")
    if (outcome == "failed") != (ticket_key is None):
        raise ValueError("ticket_key is given for created and reused and for no other outcome")
    _check_pattern(ticketctl_attempt_id, TICKETCTL_ATTEMPT_ID_RE, "ticketctl_attempt_id")
    cursor = conn.execute(
        "UPDATE attempts SET outcome = ?, ticket_key = ?, "
        "ticketctl_attempt_id = COALESCE(?, ticketctl_attempt_id), ended_at = ? "
        "WHERE draft_id = ? AND n = ? AND outcome = 'unknown'",
        (outcome, ticket_key, ticketctl_attempt_id, utc_now() if now is None else now, draft_id, n),
    )
    return cursor.rowcount == 1


def resolve_unknown_attempts(
    conn: sqlite3.Connection,
    draft_id: str,
    generation: int,
    ticket_key: str,
    *,
    now: str | None = None,
) -> int:
    """T15: every ``unknown`` attempt of ``generation`` becomes ``reused``; returns how many."""
    _check_generation(generation)
    _check_ticket_key(ticket_key, "ticket_key", nullable=False)
    cursor = conn.execute(
        "UPDATE attempts SET outcome = 'reused', ticket_key = ?, ended_at = ? "
        "WHERE draft_id = ? AND generation = ? AND outcome = 'unknown'",
        (ticket_key, utc_now() if now is None else now, draft_id, generation),
    )
    return cursor.rowcount


# --- derived ---------------------------------------------------------------------


def rest_status(draft: Draft) -> str:
    """The status of a draft when no write is in flight (interface: Draft record and statuses)."""
    if any(a.generation == draft.generation and a.outcome == "unknown" for a in draft.attempts):
        return "unknown"
    if draft.created_key and draft.sprint.step in ("failed", "pending"):
        return "sprint_failed"
    if draft.created_key and any(link.step in ("failed", "pending") for link in draft.links):
        return "links_failed"
    if draft.created_key:
        return "created"
    return "ready"


def failure_json(failure: Failure | None) -> dict[str, Any] | None:
    """The ``failure`` member of the list row and of the draft object."""
    return None if failure is None else _failure_to_json(failure)


def _attempt_json(attempt: Attempt) -> dict[str, Any]:
    return {
        "n": attempt.n,
        "generation": attempt.generation,
        "key": attempt.key,
        "site": attempt.site,
        "project": attempt.project,
        "plan_sha256": attempt.plan_sha256,
        "body_sha256": attempt.body_sha256,
        "started_at": attempt.started_at,
        "outcome": attempt.outcome,
        "attempt_id": attempt.attempt_id,
        "ticketctl_attempt_id": attempt.ticketctl_attempt_id,
        "ticket_key": attempt.ticket_key,
    }


def draft_json(draft: Draft, *, include_body: bool = False) -> dict[str, Any]:
    """The Draft object of ``show --json`` (``schemas/defs.json`` ``draft``).

    Never holds ``run_token``. ``body_md`` only with ``include_body``.
    """
    body = draft.body_md
    out: dict[str, Any] = {
        "draft_id": draft.draft_id,
        "status": draft.status,
        "origin": draft.origin,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
        "site": draft.site,
        "project": draft.project,
        "repo": draft.repo,
        "type": draft.type,
        "title": draft.title,
    }
    if include_body:
        out["body_md"] = body
    out.update(
        {
            "sizes": {
                "title": len(draft.title or ""),
                "body": len(body or ""),
            },
            "body_sha256": None if body is None else hashlib.sha256(body.encode()).hexdigest(),
            "parent": draft.parent,
            "assignee": draft.assignee,
            "ticket_labels": list(draft.ticket_labels),
            "fields": draft.fields,
            "notes": draft.notes,
            "overrides": list(draft.overrides),
            "seed": _seed_to_json(draft.seed),
            "warnings": [_warning_to_json(w) for w in draft.warnings],
            "agent_id": draft.agent_id,
            "artifact": (
                None
                if draft.artifact is None
                else {"sha256": draft.artifact.sha256, "size": draft.artifact.size}
            ),
            "failure": None if draft.failure is None else _failure_to_json(draft.failure),
            "generation": draft.generation,
            "created_key": draft.created_key,
            "created_url": draft.created_url,
            "sprint": _sprint_to_json(draft.sprint),
            "links": _links_to_json(draft.links),
            "attempts": [_attempt_json(a) for a in draft.attempts],
        }
    )
    return out
