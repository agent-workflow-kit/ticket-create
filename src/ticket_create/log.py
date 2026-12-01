"""``log.jsonl``: the public event log (command ends, hooks, lower calls, sessions, lease events).

Every event has a closed set of members (``EVENTS``, repeating ``schemas/log.json``): ids, codes,
counts, hashes and timestamps. The shapes limit each value to the closed character sets and
lengths of the schema, not to a closed list of words, so callers must pass only fixed codes and
never a title, body, note, model text or error message. A record the shapes refuse raises
``RecordInvalid`` and nothing is written.

Unlike the audit, a lost log record is not an error the command reports: ``LogWriter.append``
raises ``LogWriteError`` for a caller that wants to know, ``try_append`` returns False for any
failure of the write path (an unwritable file, a busy lock, a clock that raises or returns a naive
time) and raises only ``RecordInvalid``, a bug in the caller. The file is not fsynced.

``lease_callback`` is the ``on_event`` callback of ``lease.acquire``: it writes the ``lease``
event. A lease that was lost, stalled or taken over is a ``warn``, the rest ``info``. The caller
of ``gate.enter`` passes it as ``on_event`` (``gate.enter`` only forwards the argument; nothing
in this package wires it yet). It waits at most ``LEASE_LOCK_WAIT_SECONDS`` for the log lock, so
a held lock never stalls the lease renewer, and it never raises for a failing log.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import records
from .records import (
    Check,
    Clock,
    ReadResult,
    RecordFile,
    RecordInvalid,
    RecordWriteError,
    Shape,
    boolean,
    mapping,
    nullable,
    one_of,
    text,
    whole,
)
from .state import LOG_NAME

LEVELS = ("debug", "info", "warn", "error")
LEASE_ACTIONS = ("acquired", "released", "taken_over", "lost", "stalled")
COUNTS_MAX = 32
LEASE_LOCK_WAIT_SECONDS = 0.25


class LogWriteError(RecordWriteError):
    """The log record could not be written."""


@dataclass(frozen=True)
class Event:
    """One event's members. ``order`` is the schema's property order (the order written)."""

    required: Mapping[str, Check]
    optional: Mapping[str, Check]
    order: tuple[str, ...]


_COMMON = {"ts": text("ts"), "seq": whole(1)}
_EXIT = nullable(whole(-(2**63), 2**63))
_DRAFT = text("draft_id")

EVENTS: Mapping[str, Event] = {
    "command": Event(
        {
            "command": records.enum("command_name"),
            "exit_code": whole(0, 255),
            "duration_ms": whole(0),
        },
        {
            "draft_id": _DRAFT,
            "plan_sha256": text("sha256"),
            "artifact_sha256": text("sha256"),
            "counts": mapping(text("code"), whole(0), max_items=COUNTS_MAX),
        },
        (
            "command",
            "exit_code",
            "duration_ms",
            "draft_id",
            "plan_sha256",
            "artifact_sha256",
            "counts",
        ),
    ),
    "hook_result": Event(
        {"hook": records.enum("hook_name"), "exit_code": _EXIT, "timed_out": boolean},
        {
            "object_id": _DRAFT,
            "duration_ms": whole(0),
            "async": boolean,
            "vetoed": boolean,
            "decision_ids": records.array(text("decision_id"), max_items=records.DECISION_IDS_MAX),
        },
        (
            "hook",
            "object_id",
            "exit_code",
            "duration_ms",
            "timed_out",
            "async",
            "vetoed",
            "decision_ids",
        ),
    ),
    "lower_call": Event(
        {"tool": one_of("ticketctl", "agent-spawn"), "call": text("code"), "exit_code": _EXIT},
        {"duration_ms": whole(0), "draft_id": _DRAFT},
        ("tool", "call", "exit_code", "duration_ms", "draft_id"),
    ),
    "session": Event(
        {"draft_id": _DRAFT, "outcome": records.enum("session_outcome")},
        {
            "agent_id": text("agent_id"),
            "phase": records.enum("session_phase"),
            "end_reason": text("end_reason"),
        },
        ("draft_id", "agent_id", "phase", "outcome", "end_reason"),
    ),
    "draft_state": Event(
        {
            "draft_id": _DRAFT,
            "from": nullable(records.enum("status")),
            "to": records.enum("status"),
            "reason": text("code"),
        },
        {},
        ("draft_id", "from", "to", "reason"),
    ),
    "lease": Event(
        {"draft_id": _DRAFT, "action": one_of(*LEASE_ACTIONS)}, {}, ("draft_id", "action")
    ),
    "warning": Event(
        {"code": text("code")},
        {"draft_id": _DRAFT, "key": text("ticket_key", max_len=records.TICKET_KEY_MAX)},
        ("code", "draft_id", "key"),
    ),
}


def validate_record(record: Mapping[str, Any]) -> None:
    """Raise ``RecordInvalid`` unless ``record`` is what ``schemas/log.json`` allows."""
    event = record.get("event")
    spec = EVENTS.get(event) if isinstance(event, str) else None
    if spec is None:
        raise RecordInvalid("log record: unknown event")
    body = {k: v for k, v in record.items() if k != "event"}
    required = {**_COMMON, "level": one_of(*LEVELS), **spec.required}
    Shape(required, spec.optional).check(f"log record {event}", body)


class LogWriter:
    def __init__(self, file: RecordFile) -> None:
        self._file = file

    def append(self, event: str, *, level: str, **fields: Any) -> dict[str, Any]:
        """Write one event and return the record. Raises ``LogWriteError`` or ``RecordInvalid``."""
        return self._append(event, level, fields, None)

    def _append(
        self, event: str, level: str, fields: Mapping[str, Any], lock_wait: float | None
    ) -> dict[str, Any]:
        spec = EVENTS.get(event)
        if spec is None:
            raise RecordInvalid("log record: unknown event")
        if "event" in fields or "level" in fields:
            raise RecordInvalid("log record: event and level are not fields")
        ordered = {k: fields[k] for k in spec.order if k in fields}
        rest = {k: v for k, v in fields.items() if k not in ordered}
        return self._file.append(
            {"level": level, "event": event, **ordered, **rest}, lock_wait=lock_wait
        )

    def try_append(self, event: str, *, level: str, **fields: Any) -> bool:
        """``append`` for a caller that does not care: False when the write fails for any reason.

        That includes a clock that raises or returns a naive time. A record the shapes refuse
        still raises ``RecordInvalid``: that is a bug in the caller, not an environment failure.
        """
        return self._try(event, level, fields, None)

    def _try(
        self, event: str, level: str, fields: Mapping[str, Any], lock_wait: float | None
    ) -> bool:
        try:
            self._append(event, level, fields, lock_wait)
        except RecordInvalid:
            raise
        except Exception:
            return False
        return True


def open_log(state_dir: Path, *, clock: Clock | None = None) -> LogWriter:
    """The writer of ``<state_dir>/log.jsonl``. Nothing is opened until the first append."""
    return LogWriter(
        RecordFile(
            state_dir / LOG_NAME,
            name=LOG_NAME,
            validate=validate_record,
            fsync=False,
            clock=clock,
            error=LogWriteError,
        )
    )


def read(state_dir: Path, *, after_seq: int = 0, limit: int = 10_000) -> ReadResult:
    return records.read_records(
        state_dir / LOG_NAME, validate_record, after_seq=after_seq, limit=limit, name=LOG_NAME
    )


def lease_callback(writer: LogWriter) -> Callable[[str, str], None]:
    """The ``on_event(action, draft_id)`` callback of ``lease.acquire`` that logs the event."""

    def on_event(action: str, draft_id: str) -> None:
        level = "info" if action in ("acquired", "released") else "warn"
        writer._try(
            "lease",
            level,
            {"draft_id": draft_id, "action": action},
            LEASE_LOCK_WAIT_SECONDS,
        )

    return on_event
