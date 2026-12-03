"""The append-only JSON-lines files ``audit.jsonl`` and ``log.jsonl`` (interface: Audit and log).

Writing (``RecordFile.append``)
    One record is one line: compact ASCII JSON and a newline, written with a single
    ``write`` call on a descriptor opened ``O_APPEND`` through ``state.open_state_file`` (mode
    0600, no symlink, no extra hard link, owned by the caller). The file is locked with
    ``flock`` for the whole step "find the last ``seq``, append the next record", so a line is
    never interleaved with another and ``seq`` is monotonic per file across threads and
    processes. A record is validated before the file is touched and may not exceed
    ``MAX_RECORD_BYTES``. A short write or a failed ``fsync`` is cut off again (the lock is still
    held), so a failed append leaves nothing behind; a crash that does leave one is repaired by
    starting the next record on a new line. ``fsync`` is a per-file policy (audit: yes, log: no).

Reading (``read_records``)
    A streaming reader with a per-line cap and a record limit; a line that is not valid JSON, is
    not an object with a positive integer ``seq``, repeats a key, has a non-finite number or fails
    the validator is skipped and counted, never repeated. A last line without a newline is a
    write in progress and is ignored.

Nothing here knows what a field means; ``audit.py`` and ``log.py`` hold the closed shapes. They
limit values to the closed character sets and lengths of the schemas, not to a closed list of
words, so callers must pass only fixed codes, never free text. Error messages name the leaf file
only and never a value.

Shapes (``DEF_PATTERNS``, ``DEF_ENUMS``) repeat ``schemas/defs.json``; the tests compare them.
``re.fullmatch`` is used everywhere: a trailing newline never matches.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .state import StateError, open_state_file

MAX_RECORD_BYTES = 8192
MAX_SEQ = 2**53
LOCK_WAIT_SECONDS = 5.0
TAIL_WINDOW = 64 * 1024
TAIL_LIMIT = 16 * 1024 * 1024
MAX_TAIL_LINES = 4096  # candidate lines (those naming a seq) the last-seq scan will examine
READ_CHUNK = 64 * 1024
SEQ_MAX_DIGITS = 18

Clock = Callable[[], datetime]
Validator = Callable[[Mapping[str, Any]], None]
Check = Callable[[object], bool]


class RecordInvalid(ValueError):
    """A record the schema does not allow. The message names a field, never a value."""


class RecordWriteError(Exception):
    """The file could not be opened, locked, written or synced. ``file`` is the leaf name."""

    def __init__(self, file: str, message: str) -> None:
        super().__init__(f"{file}: {message}")
        self.file = file
        self.message = message


# --- shapes -------------------------------------------------------------------------------------

DEF_PATTERNS: Mapping[str, str] = {
    "draft_id": "^[0-9a-f]{32}$",
    "sha256": "^[0-9a-f]{64}$",
    "ts": "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?Z$",
    "actor": "^(?:human|auto):[A-Za-z0-9._@-]{1,64}$",
    "decision_id": "^[A-Za-z0-9._:@/-]{1,128}$",
    "code": "^[a-z][a-z0-9_]{0,63}$",
    "ticket_key": "^[A-Z][A-Z0-9_]*-[0-9]+$",
    "link_other": "^[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}$",
    "agent_id": "^ag-[a-z2-7]{8}$",
    "attempt_id": "^[A-Za-z0-9_-]{22}$",
    "ticketctl_attempt_id": "^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    "dedupe_key": "^ticket-create:[0-9a-f]{32}(?::[1-9][0-9]{0,8})?$",
    "end_reason": "^[a-z][a-z0-9_]{0,63}$",
}

DEF_ENUMS: Mapping[str, tuple[str, ...]] = {
    "origin": ("interactive", "headless"),
    "status": (
        "drafting",
        "ready",
        "failed",
        "abandoned",
        "created",
        "sprint_failed",
        "links_failed",
        "unknown",
    ),
    "command_name": (
        "draft",
        "create",
        "list",
        "show",
        "discard",
        "prune",
        "validate",
        "export",
    ),
    "hook_name": ("pre-draft", "pre-create", "post-draft", "post-create"),
    "session_phase": ("launch", "session"),
    "session_outcome": (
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
    ),
}

TICKET_KEY_MAX = 160
DECISION_IDS_MAX = 16


def text(def_name: str, *, max_len: int | None = None) -> Check:
    """A string that fully matches the ``schemas/defs.json`` pattern of ``def_name``."""
    pattern = DEF_PATTERNS[def_name]

    def check(value: object) -> bool:
        if not isinstance(value, str):
            return False
        if max_len is not None and len(value) > max_len:
            return False
        return re.fullmatch(pattern, value) is not None

    return check


def one_of(*values: str) -> Check:
    return lambda value: isinstance(value, str) and value in values


def enum(def_name: str) -> Check:
    return one_of(*DEF_ENUMS[def_name])


def whole(minimum: int = 0, maximum: int | None = None) -> Check:
    """An integer in range; a bool or a float is not one."""

    def check(value: object) -> bool:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value >= minimum
            and (maximum is None or value <= maximum)
        )

    return check


def boolean(value: object) -> bool:
    return isinstance(value, bool)


def nullable(check: Check) -> Check:
    return lambda value: value is None or check(value)


def either(*checks: Check) -> Check:
    return lambda value: any(c(value) for c in checks)


def array(item: Check, *, max_items: int, unique: bool = False) -> Check:
    def check(value: object) -> bool:
        if not isinstance(value, list) or len(value) > max_items:
            return False
        if not all(item(v) for v in value):
            return False
        return not unique or len(set(map(str, value))) == len(value)

    return check


def mapping(keys: Check, values: Check, *, max_items: int) -> Check:
    def check(value: object) -> bool:
        return (
            isinstance(value, dict)
            and len(value) <= max_items
            and all(keys(k) and values(v) for k, v in value.items())
        )

    return check


@dataclass(frozen=True)
class Shape:
    """A closed object: its required and optional members, each with a checker.

    ``member_order`` is the order the writer renders (the schema's property order); it defaults
    to the required members, then the optional ones.
    """

    required: Mapping[str, Check]
    optional: Mapping[str, Check]
    member_order: tuple[str, ...] | None = None

    @property
    def order(self) -> tuple[str, ...]:
        return self.member_order or (*self.required, *self.optional)

    def check(self, where: str, value: object) -> None:
        """Raise ``RecordInvalid`` naming ``where`` and the member; never the value."""
        if not isinstance(value, dict):
            raise RecordInvalid(f"{where}: not an object")
        for key in value:
            if key not in self.required and key not in self.optional:
                raise RecordInvalid(f"{where}: member {_safe_key(key)} is not allowed")
        for key, check in {**self.required, **self.optional}.items():
            if key not in value:
                if key in self.required:
                    raise RecordInvalid(f"{where}: member {key} is missing")
                continue
            if not check(value[key]):
                raise RecordInvalid(f"{where}: member {key} is invalid")

    def ordered(self, value: Mapping[str, Any]) -> dict[str, Any]:
        """``value`` with its members in shape order (unknown members last, for the check)."""
        known = {k: value[k] for k in self.order if k in value}
        return {**known, **{k: v for k, v in value.items() if k not in known}}


def _safe_key(key: object) -> str:
    """A member name for a message: only if it is a short plain word, else a placeholder."""
    if isinstance(key, str) and re.fullmatch(r"[a-z_]{1,32}", key):
        return key
    return "(other)"


# --- timestamps and lines -----------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_ts(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("the clock must return a datetime with a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def render_line(record: Mapping[str, Any]) -> bytes:
    """Compact ASCII JSON and a newline; a non-finite number is refused."""
    try:
        return (
            json.dumps(record, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        ).encode("ascii") + b"\n"
    except (ValueError, TypeError, RecursionError):
        raise RecordInvalid("record: not serializable") from None


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def parse_line(line: bytes) -> dict[str, Any] | None:
    """The object on a line, or ``None`` when it is not JSON, not an object or has a bad seq."""
    try:
        doc = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    seq = doc.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq <= MAX_SEQ:
        return None
    return doc


# --- writing ------------------------------------------------------------------------------------


class RecordFile:
    """One append-only JSONL file. Cheap: it holds no descriptor between calls."""

    def __init__(
        self,
        path: Path,
        *,
        name: str,
        validate: Validator,
        fsync: bool,
        clock: Clock | None = None,
        error: type[RecordWriteError] = RecordWriteError,
        lock_wait: float = LOCK_WAIT_SECONDS,
    ) -> None:
        self.path = path
        self.name = name
        self._validate = validate
        self._fsync = fsync
        self._clock = clock or utc_now
        self._error = error
        self._lock_wait = lock_wait

    def _fail(self, message: str) -> RecordWriteError:
        return self._error(self.name, message)

    def append(
        self, fields: Mapping[str, Any], *, lock_wait: float | None = None
    ) -> dict[str, Any]:
        """Validate and append one record; return it with its ``ts`` and ``seq``.

        ``fields`` must not hold ``ts`` or ``seq``. ``lock_wait`` replaces the file's wait for
        the lock for this call. Raises ``RecordInvalid`` (nothing touched)
        or the file's ``RecordWriteError`` type (nothing left behind except, after a crash, a
        half line the next append steps over).
        """
        if "ts" in fields or "seq" in fields:
            raise RecordInvalid("record: ts and seq are set by the writer")
        ts = format_ts(self._clock())
        self._check({"ts": ts, "seq": 1, **fields})
        try:
            fd = open_state_file(self.path, append=True)
        except StateError as exc:
            raise self._fail(exc.message) from None
        except OSError as exc:
            raise self._fail(f"cannot open: {os.strerror(exc.errno or errno.EIO)}") from None
        try:
            self._lock(fd, self._lock_wait if lock_wait is None else lock_wait)
            return self._append_locked(fd, ts, fields)
        except OSError as exc:
            raise self._fail(f"cannot write: {os.strerror(exc.errno or errno.EIO)}") from None
        finally:
            os.close(fd)  # also releases the lock

    def _check(self, record: Mapping[str, Any]) -> None:
        self._validate(record)
        if len(render_line(record)) > MAX_RECORD_BYTES:
            raise RecordInvalid("record: too large")

    def _lock(self, fd: int, wait: float) -> None:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise self._fail("busy: another writer holds the file") from None
                time.sleep(0.005)

    def _append_locked(self, fd: int, ts: str, fields: Mapping[str, Any]) -> dict[str, Any]:
        size = os.fstat(fd).st_size
        last = _last_seq(fd, size, self._fail, self._validate)
        if last >= MAX_SEQ:
            raise self._fail("the sequence number is exhausted")
        record = {"ts": ts, "seq": last + 1, **fields}
        self._check(record)
        data = render_line(record)
        if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data  # step over a half line a crash left behind
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise self._fail("cannot write: short write")
            if self._fsync:
                os.fsync(fd)
        except (OSError, RecordWriteError):
            # The lock is still held, so no other record follows the cut. A record that is not
            # complete or not durable must not stay: the caller is told the write failed.
            try:
                os.ftruncate(fd, size)
            except OSError:
                raise self._fail(
                    "cannot write: the record may remain in the file (the rollback failed)"
                ) from None
            raise
        return record


def _last_seq(
    fd: int, size: int, fail: Callable[[str], RecordWriteError], validate: Validator
) -> int:
    """The ``seq`` of the last valid record (0 for none), reading backwards from the end.

    A line counts only if it parses and passes the file's validator: a foreign line never
    sets the next ``seq``.
    """
    window = TAIL_WINDOW
    examined = 0
    while True:
        window = min(window, TAIL_LIMIT)
        start = max(0, size - window)
        data = os.pread(fd, size - start, start)
        parts = data.split(b"\n")
        if start > 0:
            parts = parts[1:]  # the first part may start mid-line
        for part in reversed(parts):
            if b'"seq"' not in part:
                continue  # cannot be a valid record
            examined += 1
            if examined > MAX_TAIL_LINES:
                raise fail("cannot find the last sequence number")
            doc = parse_line(part)
            if doc is not None and _valid(validate, doc):
                return int(doc["seq"])
        if start == 0:
            return 0
        if window >= TAIL_LIMIT:
            raise fail("cannot find the last sequence number")
        window *= 4


def _valid(validate: Validator, doc: Mapping[str, Any]) -> bool:
    try:
        validate(doc)
    except RecordInvalid:
        return False
    return True


# --- reading ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadResult:
    records: list[dict[str, Any]]
    skipped: int  # lines scanned that were not valid records
    truncated: bool  # more matching records exist than ``limit``


def _lines(fd: int) -> Iterator[bytes | None]:
    """Complete lines; ``None`` stands for a line longer than ``MAX_RECORD_BYTES``.

    Memory is bounded by the cap, whatever the file holds. A last line with no newline is
    dropped (a write in progress).
    """
    pending = bytearray()
    overlong = False
    while chunk := os.read(fd, READ_CHUNK):
        start = 0
        while True:
            end = chunk.find(b"\n", start)
            if end < 0:
                if not overlong:
                    pending += chunk[start:]
                    if len(pending) > MAX_RECORD_BYTES:
                        overlong = True
                        pending.clear()
                break
            if not overlong:
                pending += chunk[start:end]
            yield None if overlong or len(pending) > MAX_RECORD_BYTES else bytes(pending)
            pending.clear()
            overlong = False
            start = end + 1


def _open_read_only(path: Path, leaf: str) -> int | None:
    """Open ``path`` for reading only: no create, no chmod, no repair. ``None`` if missing."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RecordWriteError(leaf, "cannot open (a symlink is refused)") from None
        raise RecordWriteError(
            leaf, f"cannot open: {os.strerror(exc.errno or errno.EIO)}"
        ) from None
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise RecordWriteError(
            leaf, f"cannot open: {os.strerror(exc.errno or errno.EIO)}"
        ) from None
    problem = None
    if st.st_uid != os.geteuid():
        problem = "is not owned by the current user"
    elif not stat.S_ISREG(st.st_mode):
        problem = "is not a regular file"
    elif st.st_nlink != 1:
        problem = "has more than one hard link"
    if problem:
        os.close(fd)
        raise RecordWriteError(leaf, problem)
    return fd


def read_records(
    path: Path,
    validate: Validator,
    *,
    after_seq: int = 0,
    limit: int = 10_000,
    name: str | None = None,
) -> ReadResult:
    """The valid records of ``path`` with ``seq > after_seq``, in file order, at most ``limit``.

    A missing file is empty. The reader never creates, repairs or changes the file: it opens it
    read-only and refuses, with ``RecordWriteError``, a symlink, anything but a regular file, an
    extra hard link or a foreign owner.
    """
    leaf = name or path.name
    fd = _open_read_only(path, leaf)
    if fd is None:
        return ReadResult([], 0, False)
    found: list[dict[str, Any]] = []
    skipped = 0
    try:
        for line in _lines(fd):
            if line is None:
                skipped += 1
                continue
            if not line.strip():
                continue
            doc = parse_line(line)
            if doc is None:
                skipped += 1
                continue
            try:
                validate(doc)
            except RecordInvalid:
                skipped += 1
                continue
            if doc["seq"] <= after_seq:
                continue
            if len(found) >= limit:
                return ReadResult(found, skipped, True)
            found.append(doc)
    except OSError as exc:
        raise RecordWriteError(
            leaf, f"cannot read: {os.strerror(exc.errno or errno.EIO)}"
        ) from None
    finally:
        os.close(fd)
    return ReadResult(found, skipped, False)
