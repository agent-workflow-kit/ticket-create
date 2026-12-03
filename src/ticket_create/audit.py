"""``audit.jsonl``: the public record of every write attempt and every draft run.

An ``attempted`` record is written just before each ``ticketctl create --yes`` and
``sprint add --yes`` call and an ``outcome`` record closes it, both with the same
``attempt_id`` (``new_attempt_id``); a draft run and an ``accept`` write one ``outcome`` record
with a null ``attempt_id``. This module is the writer API; the callers are the ``create`` and
``draft`` commands (#36, #37, #27).

The file holds only closed codes, ids, hashes, counts and timestamps: every member is checked
against a closed shape (``schemas/audit.json``, repeated here because the schemas are not shipped
with the package and ``jsonschema`` is a test-only dependency; ``tests/test_audit.py`` proves the
two agree). The shapes limit each value to the closed character sets and lengths of the schema
(ids, hashes, closed codes), not to a closed list of words, so callers must pass only fixed codes
and never a title, a body, a note, an error message or model text.

A failed write raises ``AuditWriteError``, which the step 6 of ``create`` maps to exit 1 before any
state change and before any ticketctl call. A record the shapes refuse raises ``RecordInvalid``
(a bug in the caller; exit 1 as well, nothing written).

The file is fsynced after every record: an ``attempted`` record must be on disk before the
write call it announces.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import records
from .records import (
    Clock,
    ReadResult,
    RecordFile,
    RecordInvalid,
    RecordWriteError,
    Shape,
    array,
    boolean,
    either,
    nullable,
    one_of,
    text,
    whole,
)
from .state import AUDIT_NAME

PHASES = ("attempted", "outcome")
ACTIONS = ("create", "sprint_add", "link_add", "draft")
OUTCOMES = (
    "attempted",
    "created",
    "reused",
    "accepted",
    "failed",
    "unknown",
    "done",
    "ready",
    "abandoned",
)
OVERRIDES = (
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
)
WRITE_ACTIONS = (
    "create",
    "sprint_add",
    "link_add",
)  # the actions that have an ``attempted`` record
LINK_ADD_FAILED_CODES = frozenset(
    {
        "vetoed",
        "lower_failed",
        "escalated",
        "ambiguous",
        "blocked",
        "internal",
        "tool_missing",
        "stale_ticket",
        "link_invalid",
        "not_found",
        "not_sent",
    }
)
"""The ``code`` of a ``failed`` outcome of a ``link_add``: ``not_sent`` is the only code of a call
that was never started (interface: Link step, Failures)."""


class AuditWriteError(RecordWriteError):
    """The audit record could not be written. ``create`` step 6 maps it to exit 1."""


_SITE_PROJECT = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[A-Z][A-Z0-9_]*"
_TARGET = either(
    text("draft_id"), lambda v: isinstance(v, str) and re.fullmatch(_SITE_PROJECT, v) is not None
)

INPUTS = Shape(
    required={},
    optional={
        "draft_id": text("draft_id"),
        "dedupe_key": text("dedupe_key"),
        "plan_sha256": text("sha256"),
        "body_sha256": text("sha256"),
        "origin": records.enum("origin"),
        "overrides": array(one_of(*OVERRIDES), max_items=11, unique=True),
        "override_count": whole(0, 64),
        "override_escalation": nullable(one_of("ticketctl")),
        "pre_create_override": lambda v: v is True,
        "agent_id": text("agent_id"),
        "link": lambda v: _link_input(v),
    },
)

_LINK = Shape(
    required={
        "n": whole(1, 5),
        "direction": one_of("inward", "outward"),
        "other": text("link_other"),
        "type_sha256": text("sha256"),
    },
    optional={},
)


def _link_input(value: object) -> bool:
    """The ``link`` input of a ``link_add`` record: the key and a hash, never the type name."""
    try:
        _LINK.check("audit record link", value)
    except RecordInvalid:
        return False
    return True


RESULT = Shape(
    required={"outcome": one_of(*OUTCOMES)},
    optional={
        "key": nullable(text("ticket_key", max_len=records.TICKET_KEY_MAX)),
        "reused": boolean,
        "ticketctl_attempt_id": nullable(text("ticketctl_attempt_id")),
        "code": nullable(text("code")),
    },
    member_order=("key", "reused", "ticketctl_attempt_id", "outcome", "code"),
)

_DECISION = text("decision_id")

RECORD = Shape(
    required={
        "ts": text("ts"),
        "seq": whole(1),
        "phase": one_of(*PHASES),
        "attempt_id": nullable(text("attempt_id")),
        "actor": text("actor"),
        "decision_id": either(
            _DECISION, array(_DECISION, max_items=records.DECISION_IDS_MAX), lambda v: v is None
        ),
        "action": one_of(*ACTIONS),
        "target": _TARGET,
        "inputs": lambda v: isinstance(v, dict),
        "result": lambda v: v is None or isinstance(v, dict),
    },
    optional={},
)


def validate_record(record: Mapping[str, Any]) -> None:
    """Raise ``RecordInvalid`` unless ``record`` is what ``schemas/audit.json`` allows."""
    RECORD.check("audit record", record)
    INPUTS.check("audit record inputs", record["inputs"])
    if record["result"] is not None:
        RESULT.check("audit record result", record["result"])
        _check_link_record(record)


def _check_link_record(record: Mapping[str, Any]) -> None:
    """A ``link_add`` record names its link; a ``failed`` one carries a code of the closed set."""
    if record["action"] != "link_add":
        if "link" in record["inputs"]:
            raise RecordInvalid("audit record: only a link_add record has a link input")
        return
    if "link" not in record["inputs"]:
        raise RecordInvalid("audit record: a link_add record names its link")
    result = record["result"]
    if result["outcome"] == "failed" and result.get("code") not in LINK_ADD_FAILED_CODES:
        raise RecordInvalid("audit record: a failed link_add has a code of the closed set")


def new_attempt_id() -> str:
    """A fresh ticket-create attempt id: 128 random bits, URL-safe base64 without padding."""
    return secrets.token_urlsafe(16)


@dataclass(frozen=True)
class AuditEntry:
    """What a caller says; the writer adds ``ts`` and ``seq``.

    ``decision_ids`` is written as the ``decision_id`` list. An ``attempted`` entry needs an
    ``attempt_id``, an action of ``create``, ``sprint_add`` or ``link_add`` and the result
    ``{"outcome": "attempted"}``; an ``outcome`` entry never says ``attempted``.
    """

    phase: str
    attempt_id: str | None
    actor: str
    decision_ids: Sequence[str]
    action: str
    target: str
    inputs: Mapping[str, Any]
    result: Mapping[str, Any] | None


def _check_pairing(entry: AuditEntry) -> None:
    outcome = entry.result.get("outcome") if isinstance(entry.result, Mapping) else None
    if entry.phase == "attempted":
        if entry.attempt_id is None:
            raise RecordInvalid("audit record: an attempted record needs an attempt id")
        if entry.action not in WRITE_ACTIONS:
            raise RecordInvalid(
                "audit record: an attempted record needs the action create, sprint_add or link_add"
            )
        if outcome != "attempted" or set(entry.result or {}) != {"outcome"}:
            raise RecordInvalid(
                "audit record: an attempted record needs the result outcome attempted only"
            )
    elif outcome == "attempted":
        raise RecordInvalid("audit record: an outcome record cannot say attempted")


def _fields(entry: AuditEntry) -> dict[str, Any]:
    if isinstance(entry.decision_ids, str) or not isinstance(entry.decision_ids, Sequence):
        raise RecordInvalid("audit record: decision_ids must be a list")
    if not isinstance(entry.inputs, Mapping) or not (
        entry.result is None or isinstance(entry.result, Mapping)
    ):
        raise RecordInvalid("audit record: inputs and result must be objects")
    result = None if entry.result is None else RESULT.ordered(entry.result)
    return {
        "phase": entry.phase,
        "attempt_id": entry.attempt_id,
        "actor": entry.actor,
        "decision_id": list(entry.decision_ids),
        "action": entry.action,
        "target": entry.target,
        "inputs": INPUTS.ordered(entry.inputs),
        "result": result,
    }


class AuditWriter:
    def __init__(self, file: RecordFile) -> None:
        self._file = file

    def append(self, entry: AuditEntry) -> dict[str, Any]:
        """Write one record and return it. Raises ``AuditWriteError`` or ``RecordInvalid``."""
        _check_pairing(entry)
        return self._file.append(_fields(entry))


def _file_path(state_dir: Path) -> Path:
    return state_dir / AUDIT_NAME


def open_audit(state_dir: Path, *, clock: Clock | None = None) -> AuditWriter:
    """The writer of ``<state_dir>/audit.jsonl``. Nothing is opened until the first append."""
    return AuditWriter(
        RecordFile(
            _file_path(state_dir),
            name=AUDIT_NAME,
            validate=validate_record,
            fsync=True,
            clock=clock,
            error=AuditWriteError,
        )
    )


def read(state_dir: Path, *, after_seq: int = 0, limit: int = 10_000) -> ReadResult:
    """The valid records after ``after_seq`` (bounded; see ``records.read_records``)."""
    return records.read_records(
        _file_path(state_dir), validate_record, after_seq=after_seq, limit=limit, name=AUDIT_NAME
    )
