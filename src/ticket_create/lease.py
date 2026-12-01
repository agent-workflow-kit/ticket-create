"""The per-draft lease (interface: Concurrency; design D-11).

One row of the ``lease`` table per held lease: the holder's PID and process start
identity, a wall-clock expiry and a random 128-bit ``token`` set at every
acquisition. The time to live is 60 seconds and the holder renews every 20.

Rules this module enforces:

* **Acquire.** An absent row is inserted. A row whose holder is dead (no process with
  that PID, or one with another start identity: a reused PID) or whose expiry passed
  by more than one time to live is taken over with a fresh token (``taken_over``).
  Anything else is :class:`LeaseHeld` (exit 12 ``unavailable``, reason ``locked``).
  A holder is judged only by its exact PID plus start identity; an unreadable start
  identity counts as alive. Every write is compare-and-set on the row just read, so
  two contenders can never both win.
* **Token check.** :meth:`Lease.transaction` opens ``BEGIN IMMEDIATE`` and, inside it,
  checks that the row still carries this lease's token; otherwise it rolls back, then
  marks the lease lost (the ``lost`` event fires after the rollback) and raises
  :class:`LeaseLost` before the body runs. Because the check
  and the body share one write transaction, a takeover cannot land between them.
  Every draft-changing write goes through it (or through :func:`token_matches` inside
  the caller's own ``BEGIN IMMEDIATE``).
* **Freshness.** :meth:`Lease.check_fresh` (and ``transaction(fresh=True)``, used before
  T10 and before ``sprint add --yes``) refuses when the last successful renewal is
  older than the time to live on either clock. The monotonic clock does not count a
  suspend on every platform, the wall clock does but can step backwards, so the larger
  of the two ages decides (a negative age counts as zero). A holder that slept through
  its expiry is refused here, and a takeover after the sleep also leaves its token
  stale, so it cannot write either way.
* **Renewal.** :meth:`Lease.renewing` runs a daemon thread that renews every
  ``interval`` seconds on its *own* connection (``opener`` makes it inside the thread).
  A renewal that finds another token marks the lease lost (``lost``) and the thread
  ends. Any other failure is ``stalled`` (once per streak) and is retried.

Fork safety: the gateway's ``spawn_pty`` uses ``preexec_fn``, which is unsafe when
another thread holds a lock at fork time. The renewal thread holds no module-level lock
and none shared with callers: its only lock is the lease's own state lock, taken for a
few assignments and never across I/O, and its SQLite connection is private to it. A
caller must still not run its own code between ``fork`` and ``exec`` that touches a
lease or the store; the child is exec'd at once and the thread does not exist there.
A lease object used in another process than the one that acquired it (a bare fork)
raises :class:`LeaseLost` and never touches the database or takes its state lock;
``lost`` reports True there, ``renewals`` the count at the fork and ``wait_renewals``
and ``wait_lost`` answer at once without waiting.

Events (``acquired``, ``released``, ``taken_over``, ``lost``, ``stalled``) go to the
``on_event`` callback, after the database change and never inside a transaction; a
failing callback never changes the lease.

``log.lease_callback(writer)`` is the callback that writes the ``lease`` event to ``log.jsonl``;
the caller of ``gate.enter`` passes it as ``on_event`` (``gate.enter`` only forwards that argument).
"""

from __future__ import annotations

import math
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import gateway
from .state import StateError, Store, _busy, _internal, _is_busy

__all__ = [
    "RENEW_INTERVAL_SECONDS",
    "SYSTEM_CLOCK",
    "SYSTEM_PROCESSES",
    "TTL_SECONDS",
    "Clock",
    "Holder",
    "Lease",
    "LeaseError",
    "LeaseHeld",
    "LeaseLost",
    "ProcessTable",
    "StateError",
    "acquire",
    "is_held",
    "own_holder",
    "token_matches",
]

TTL_SECONDS = 60.0
RENEW_INTERVAL_SECONDS = 20.0

_ATTEMPTS = 5
_JOIN_SECONDS = 10.0
_PS_TIMEOUT = 5.0
_MAX_DRAFT_ID = 256
_STAT_START_INDEX = 19  # starttime is field 22 of /proc/PID/stat; field 3 is index 0 after "comm"


class LeaseError(StateError):
    """A lease problem: exit 12 ``unavailable`` with reason ``locked``."""

    def __init__(self, message: str) -> None:
        super().__init__("unavailable", 12, message)
        self.reason = "locked"


class LeaseHeld(LeaseError):
    """Another live holder has the lease."""


class LeaseLost(LeaseError):
    """This lease is no longer valid: taken over, released, stale or used after a fork."""


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def time(self) -> float: ...


class _SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()


SYSTEM_CLOCK: Clock = _SystemClock()


class ProcessTable(Protocol):
    def start_time(self, pid: int) -> str | None:
        """The start identity of ``pid``: None when no such process, '' when unreadable."""
        ...


@dataclass(frozen=True)
class Holder:
    pid: int
    start_time: str


def _parse_proc_stat(text: str) -> str:
    """The start time field of a ``/proc/PID/stat`` line ('' when it cannot be read).

    The command name is in parentheses and may hold spaces and parentheses, so the
    fields are counted from the last closing parenthesis.
    """
    _, sep, rest = text.rpartition(")")
    fields = rest.split()
    if not sep or len(fields) <= _STAT_START_INDEX or not fields[_STAT_START_INDEX].isdigit():
        return ""
    return fields[_STAT_START_INDEX]


class _SystemProcesses:
    """Process start identity from ``/proc`` (with the boot id), else ``ps`` via the gateway."""

    def start_time(self, pid: int) -> str | None:
        if pid <= 0:
            return None
        if Path("/proc/self/stat").is_file():
            return self._from_proc(pid)
        return self._from_ps(pid)

    @staticmethod
    def _from_proc(pid: int) -> str | None:
        try:
            text = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return None
        except OSError:
            return ""
        start = _parse_proc_stat(text)
        if not start:
            return ""
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            boot = ""
        return f"{boot}:{start}"

    @staticmethod
    def _from_ps(pid: int) -> str | None:
        res = gateway.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
            env={"PATH": "", "LC_ALL": "C", "TZ": "UTC"},  # lstart is local time: pin it
            timeout=_PS_TIMEOUT,
        )
        out = res.stdout.strip()
        if res.returncode == 0 and out:
            return f"ps:{out}"
        if res.returncode == 1 and not out and not res.timed_out and not res.not_found:
            return None
        return ""


SYSTEM_PROCESSES: ProcessTable = _SystemProcesses()


def own_holder(processes: ProcessTable = SYSTEM_PROCESSES) -> Holder:
    pid = os.getpid()
    return Holder(pid, processes.start_time(pid) or "")


def _db_error(exc: sqlite3.Error) -> StateError:
    if _is_busy(exc):
        return _busy()
    return _internal("state.db cannot be used")


def token_matches(conn: sqlite3.Connection, draft_id: str, token: str) -> bool:
    """True when the lease row of ``draft_id`` carries ``token``.

    Call it inside the caller's own ``BEGIN IMMEDIATE`` when :meth:`Lease.transaction`
    does not fit; the answer is only reliable inside that write transaction. A database
    failure is a :class:`~ticket_create.state.StateError`, never a raw SQLite error.
    """
    try:
        found = conn.execute(
            "SELECT 1 FROM lease WHERE draft_id = ? AND token = ?", (draft_id, token)
        ).fetchone()
    except sqlite3.Error as exc:
        raise _db_error(exc) from None
    return found is not None


def is_held(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    clock: Clock = SYSTEM_CLOCK,
    processes: ProcessTable = SYSTEM_PROCESSES,
) -> bool:
    """True when a live process holds the lease of ``draft_id`` (read only, no transaction).

    It is the refusal rule of :func:`acquire` read the other way: the row exists, its holder
    (PID plus start identity) is alive and its expiry has not passed by more than one time
    to live. ``list`` and the gate use it; it never changes the row.
    """
    _check_draft_id(draft_id)
    try:
        found = conn.execute(
            "SELECT pid, start_time, token, expires_at FROM lease WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise _db_error(exc) from None
    if found is None:
        return False
    if not _row_is_valid(found):
        raise _internal("state.db is damaged: the lease row is malformed")
    takeable, _expired = _takeable(found, clock, processes)
    return not takeable


def _write(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> int:
    """One statement in its own ``BEGIN IMMEDIATE`` transaction; the rows it changed."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(sql, params).rowcount
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise _db_error(exc) from None
    return changed


def _rollback(conn: sqlite3.Connection) -> None:
    """Roll back an open transaction; a database failure is a StateError. No-op outside one."""
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise _db_error(exc) from None


def _emit(on_event: Callable[[str, str], None] | None, action: str, draft_id: str) -> None:
    if on_event is None:
        return
    try:
        on_event(action, draft_id)
    except Exception:  # noqa: BLE001 - a log failure must never change the lease
        pass


def _holder_dead(pid: int, stored_start: str, processes: ProcessTable) -> bool:
    current = processes.start_time(pid)
    if current is None:
        return True
    if current == "" or stored_start == "":
        return False  # cannot tell: alive
    return current != stored_start


def _takeable(found: tuple[Any, ...], clock: Clock, processes: ProcessTable) -> tuple[bool, bool]:
    """``(takeable, expired)`` for a validated lease row: the one takeover rule.

    A row is takeable when its expiry passed by more than one time to live or its holder is
    dead. ``acquire`` takes over by it and ``is_held`` reads it the other way.
    """
    pid, start, _token, expires_at = found
    expired = clock.time() > expires_at + TTL_SECONDS
    return expired or _holder_dead(pid, start, processes), expired


def _check_draft_id(draft_id: object) -> None:
    if not isinstance(draft_id, str) or not draft_id:
        raise ValueError("draft_id must be a non-empty string")
    if len(draft_id) > _MAX_DRAFT_ID:
        raise ValueError(f"draft_id must be at most {_MAX_DRAFT_ID} characters")
    try:
        draft_id.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("draft_id must be encodable as UTF-8") from None


def _check_interval(interval: object) -> None:
    ok = (
        isinstance(interval, (int, float))
        and not isinstance(interval, bool)
        and math.isfinite(interval)
        and 0 < interval < TTL_SECONDS
    )
    if not ok:
        raise ValueError("interval must be a finite number of seconds, above 0 and below the TTL")


def _row_is_valid(found: tuple[object, ...]) -> bool:
    pid, start, token, expires_at = found
    return (
        isinstance(pid, int)
        and pid > 0
        and isinstance(start, str)
        and isinstance(token, str)
        and isinstance(expires_at, (int, float))
        and math.isfinite(expires_at)
    )


def acquire(
    store: Store,
    draft_id: str,
    *,
    opener: Callable[[], Store],
    holder: Holder | None = None,
    clock: Clock = SYSTEM_CLOCK,
    processes: ProcessTable = SYSTEM_PROCESSES,
    on_event: Callable[[str, str], None] | None = None,
    interval: float = RENEW_INTERVAL_SECONDS,
) -> Lease:
    """Take the lease of ``draft_id`` or raise :class:`LeaseHeld`.

    ``opener`` opens the renewal thread's own store (called inside that thread).
    """
    _check_draft_id(draft_id)
    _check_interval(interval)
    me = holder or own_holder(processes)
    if me.pid <= 0:
        raise ValueError("holder.pid must be positive")
    conn = store.conn
    for _ in range(_ATTEMPTS):
        try:
            found = conn.execute(
                "SELECT pid, start_time, token, expires_at FROM lease WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise _db_error(exc) from None
        if found is not None and not _row_is_valid(found):
            raise _internal("state.db is damaged: the lease row is malformed")
        token = secrets.token_hex(16)
        took_over = found is not None
        if found is None:
            mono, wall = clock.monotonic(), clock.time()
            changed = _write(
                conn,
                "INSERT INTO lease (draft_id, pid, start_time, token, expires_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (draft_id) DO NOTHING",
                (draft_id, me.pid, me.start_time, token, wall + TTL_SECONDS),
            )
        else:
            _pid, _start, old_token, expires_at = found
            takeable, expired = _takeable(found, clock, processes)
            if not takeable:
                raise LeaseHeld("the draft's lease is held by another process")
            mono, wall = clock.monotonic(), clock.time()
            # A takeover because of expiry also pins the expiry just read: a holder that
            # renewed in between is no longer expired. A dead holder cannot renew.
            guard = " AND expires_at = ?" if expired else ""
            changed = _write(
                conn,
                "UPDATE lease SET pid = ?, start_time = ?, token = ?, expires_at = ? "
                f"WHERE draft_id = ? AND token = ?{guard}",
                (
                    me.pid,
                    me.start_time,
                    token,
                    wall + TTL_SECONDS,
                    draft_id,
                    old_token,
                    *((expires_at,) if expired else ()),
                ),
            )
        if changed == 1:
            try:
                _emit(on_event, "taken_over" if took_over else "acquired", draft_id)
            except BaseException:
                # an interrupt from the callback: no Lease will be returned to release the row
                try:
                    _write(
                        conn,
                        "DELETE FROM lease WHERE draft_id = ? AND token = ?",
                        (draft_id, token),
                    )
                except StateError:
                    pass  # the interrupt is the answer; an unreleased row expires
                raise
            return Lease(draft_id, token, took_over, clock, opener, on_event, interval, mono, wall)
    raise LeaseHeld("the draft's lease is contended")


class Lease:
    """A held lease. Build one with :func:`acquire`."""

    def __init__(
        self,
        draft_id: str,
        token: str,
        took_over: bool,
        clock: Clock,
        opener: Callable[[], Store],
        on_event: Callable[[str, str], None] | None,
        interval: float,
        mono: float,
        wall: float,
    ) -> None:
        self.draft_id = draft_id
        self.token = token
        self.took_over = took_over
        self._clock = clock
        self._opener = opener
        self._on_event = on_event
        self._interval = interval
        self._owner_pid = os.getpid()
        self._cond = threading.Condition()
        self._state = "held"  # held | releasing | lost | released
        self._last_mono = mono
        self._last_wall = wall
        self._renewals = 0

    # --- state ---------------------------------------------------------------

    def _foreign(self) -> bool:
        """True in a process other than the one that acquired the lease (after a bare fork).

        The state lock may have been held by another thread at fork time and never be
        released in this process, so nothing here takes it.
        """
        return os.getpid() != self._owner_pid

    @property
    def lost(self) -> bool:
        if self._foreign():
            return True  # unusable here, as _require_usable reports
        with self._cond:
            return self._state == "lost"

    @property
    def renewals(self) -> int:
        if self._foreign():
            return self._renewals
        with self._cond:
            return self._renewals

    def wait_renewals(self, count: int, *, timeout: float) -> bool:
        """Wait until at least ``count`` renewals succeeded; False on timeout.

        A lease that is lost or released will never renew again, so the wait ends at once
        and the answer is whether the count was reached.
        """
        if self._foreign():
            return self._renewals >= count
        with self._cond:
            self._cond.wait_for(
                lambda: self._renewals >= count or self._state in ("lost", "released"), timeout
            )
            return self._renewals >= count

    def wait_lost(self, *, timeout: float) -> bool:
        """Wait until the lease is lost; False on timeout or when it was released instead."""
        if self._foreign():
            return True
        with self._cond:
            self._cond.wait_for(lambda: self._state in ("lost", "released"), timeout)
            return self._state == "lost"

    def _mark_lost(self) -> None:
        with self._cond:
            changed = self._state == "held"
            if changed:
                self._state = "lost"
                self._cond.notify_all()
        if changed:
            _emit(self._on_event, "lost", self.draft_id)

    def _mark_released(self) -> None:
        """The lease ended without a loss (no event); :meth:`release` then returns False."""
        with self._cond:
            if self._state == "held":
                self._state = "released"
                self._cond.notify_all()

    def _require_usable(self) -> None:
        if self._foreign():
            raise LeaseLost("the lease belongs to another process")
        with self._cond:
            state = self._state
        if state != "held":
            raise LeaseLost("the draft's lease is no longer held")

    # --- checks --------------------------------------------------------------

    def check_fresh(self) -> None:
        """Refuse (:class:`LeaseLost`) when the last renewal is older than the time to live."""
        self._require_usable()
        with self._cond:
            mono_age = self._clock.monotonic() - self._last_mono
            wall_age = self._clock.time() - self._last_wall
        if max(mono_age, wall_age, 0.0) > TTL_SECONDS:
            raise LeaseLost("the lease was not renewed within its time to live")

    def check_token(self, conn: sqlite3.Connection) -> None:
        """Raise :class:`LeaseLost` unless the row still carries this lease's token.

        It is the ``check_lease`` argument of ``transitions.apply``: ``apply`` runs it inside
        its own ``BEGIN IMMEDIATE``, which :meth:`transaction` cannot be nested in. It opens
        no transaction and fires no event (the renewal thread notices a takeover itself).
        Freshness (before T10 and ``sprint add --yes``) is a separate :meth:`check_fresh`.
        """
        self._require_usable()
        if not token_matches(conn, self.draft_id, self.token):
            raise LeaseLost("the draft's lease was taken over")

    @contextmanager
    def transaction(self, conn: sqlite3.Connection, *, fresh: bool = False) -> Iterator[None]:
        """A write transaction that runs only while the row still carries this token.

        ``fresh=True`` also runs :meth:`check_fresh` (before T10 and ``sprint add --yes``).
        Commits on a normal exit, rolls back on an exception.
        """
        self._require_usable()
        if fresh:
            self.check_fresh()
        if conn.in_transaction:
            raise RuntimeError("the connection is already in a transaction")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise _db_error(exc) from None
        mismatch = False
        try:
            if token_matches(conn, self.draft_id, self.token):
                yield
                if not conn.in_transaction:
                    raise RuntimeError("the body ended the transaction itself")
                try:
                    conn.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise _db_error(exc) from None
            else:
                mismatch = True
                _rollback(conn)
        except BaseException:
            _rollback(conn)
            raise
        if mismatch:  # outside the transaction, so the event never fires inside one
            self._mark_lost()
            raise LeaseLost("the draft's lease was taken over")

    # --- renewal and release -------------------------------------------------

    def _extend(self, conn: sqlite3.Connection, expires_at: float) -> bool | None:
        """Extend the expiry in one ``BEGIN IMMEDIATE`` transaction; classify a miss there too.

        None when the row carried the token and was extended. Otherwise True for a takeover
        (any lease row of the draft remains, or the draft row still exists) and False when
        both the draft row and its lease row are gone (what T2, T18 and T19 leave behind).
        A new draft has a lease before its drafts row exists, so a missing drafts row alone
        is not a deletion.
        """
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "UPDATE lease SET expires_at = ? WHERE draft_id = ? AND token = ?",
                    (expires_at, self.draft_id, self.token),
                ).rowcount
                result: bool | None = None
                if changed != 1:
                    lease_row = conn.execute(
                        "SELECT 1 FROM lease WHERE draft_id = ?", (self.draft_id,)
                    ).fetchone()
                    draft_row = conn.execute(
                        "SELECT 1 FROM drafts WHERE draft_id = ?", (self.draft_id,)
                    ).fetchone()
                    result = lease_row is not None or draft_row is not None
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as exc:
            raise _db_error(exc) from None
        return result

    def renew(self, conn: sqlite3.Connection) -> None:
        """Extend the expiry; :class:`LeaseLost` when the token is no longer in the row.

        The update and the reads that classify a miss run in one write transaction. When the
        draft row and every lease row of the draft are gone (T2, T18 and T19 delete both) the
        lease is marked released without a ``lost`` event, and :meth:`release` then returns
        False; that is not an error. Any other miss, a lease row with another token or a
        draft that still exists, is a takeover: ``lost``. A draft that has no row yet (the
        lease is acquired first) and whose lease row was taken over is therefore ``lost``.
        """
        if self._foreign():
            raise LeaseLost("the lease belongs to another process")
        with self._cond:  # one locked section: the check and the decision cannot be split
            if self._state == "releasing":
                return  # the release decides; a tick in its window is skipped
            if self._state != "held":
                raise LeaseLost("the draft's lease is no longer held")
        mono, wall = self._clock.monotonic(), self._clock.time()
        taken_over = self._extend(conn, wall + TTL_SECONDS)
        if taken_over is not None:
            if taken_over:
                self._mark_lost()
                raise LeaseLost("the draft's lease was taken over")
            # T2, T18 and T19 delete the lease row with the draft: nothing was taken over
            self._mark_released()
            raise LeaseLost("the draft was deleted")
        with self._cond:
            if self._state == "held":
                self._last_mono, self._last_wall = mono, wall
                self._renewals += 1
                self._cond.notify_all()

    def release(self, conn: sqlite3.Connection) -> bool:
        """Delete the row if it still carries this token; True when it did.

        False after T2, T18 or T19 deleted the row with the draft (and after a takeover);
        that is not an error.
        """
        if self._foreign():
            return False
        with self._cond:
            if self._state != "held":
                return False
            self._state = "releasing"  # the renewal thread skips its ticks meanwhile
        try:
            changed = _write(
                conn,
                "DELETE FROM lease WHERE draft_id = ? AND token = ?",
                (self.draft_id, self.token),
            )
        except BaseException:
            with self._cond:
                self._state = "held"  # still ours; the caller may retry
            raise
        with self._cond:
            self._state = "released"
            self._cond.notify_all()
        if changed == 1:
            _emit(self._on_event, "released", self.draft_id)
        return changed == 1

    @contextmanager
    def renewing(self) -> Iterator[None]:
        """Renew in a background thread for the duration of the block."""
        stop = threading.Event()
        thread = threading.Thread(
            target=self._renew_loop, args=(stop,), name="lease-renewal", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=_JOIN_SECONDS)

    def _renew_loop(self, stop: threading.Event) -> None:
        store: Store | None = None
        stalled = False
        try:
            while not stop.wait(self._interval):
                try:
                    if store is None:
                        store = self._opener()
                    self.renew(store.conn)
                    stalled = False
                except LeaseLost:
                    return
                except Exception:  # noqa: BLE001 - the thread must survive; reported as stalled
                    if not stalled:
                        stalled = True
                        _emit(self._on_event, "stalled", self.draft_id)
                    if store is not None:
                        store.close()
                        store = None
        finally:
            if store is not None:
                store.close()
