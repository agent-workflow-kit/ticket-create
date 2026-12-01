"""Single boundary for subprocess (and, later, HTTP) calls made by ticket-create.

Every external call goes through this module so tests can substitute fakes
(see design guide §14; the fakes live in ``tests/fakebin/``). A test fails when
any other module under ``src/`` imports ``subprocess`` or starts a process.

The API is deliberately small:

* :func:`run` starts one program as an argv list (never through a shell), waits
  for it and returns a :class:`GatewayResult`. It never raises on a non-zero
  exit, a timeout, a missing program or bad output bytes; the caller reads the
  result. It raises only for a programming error (an empty or non-string argv, a
  missing or ``None`` ``env``) or an exception that interrupts the wait (for example
  ``KeyboardInterrupt``), after the child's process group has been killed.
* :func:`spawn_pty` starts a program with a pseudo-terminal as its terminal and returns
  a :class:`PtyProcess` the caller drives (the test harness for terminal programs, #17);
  it raises :class:`PtyStartError` when the program cannot start and :class:`PtyCloseError`
  is raised by ``PtyProcess.close`` when the child could not be reaped.
* :func:`parse_sibling_json` reads a sibling tool's JSON output tolerantly:
  unknown keys are ignored and a missing required key is a failure
  (:class:`SiblingOutputError`).

Untrusted or agent-generated text must travel in files or ``stdin``, never in
``argv`` or ``env`` (CLAUDE.md); the gateway does not inspect either.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import selectors
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

DEFAULT_MAX_OUTPUT = 16 * 1024 * 1024
"""Bytes kept per output stream; the rest is read and discarded, and ``truncated`` is set."""

_JOIN_GRACE = 5.0
"""Seconds, in total, to wait for the output pumps once the process group is dead."""

MAX_JSON_DEPTH = 64
"""Deepest nesting of arrays and objects :func:`parse_sibling_json` accepts."""

_SURROGATE = re.compile("[\ud800-\udfff]")


@dataclass(frozen=True)
class GatewayResult:
    """What one call produced.

    ``returncode`` is the exit status; it is negative when the process was ended
    by a signal and ``None`` when no exit status exists (the program could not be
    started, or the call timed out and the process group was killed). A start
    failure other than a missing program (a bad ``cwd``, a NUL byte, no permission)
    has a message on ``stderr`` and ``not_found`` false. ``incomplete`` is set when
    an output pump was still running after the grace period (a process outside the
    group still holds a pipe), so ``stdout`` and ``stderr`` may be missing a tail.
    ``forwarded_signal`` is the first signal of ``forward_signals`` that arrived while the call
    ran (it was passed to the child's group), else ``None``.
    """

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    not_found: bool = False
    truncated: bool = False
    incomplete: bool = False
    forwarded_signal: int | None = None

    @property
    def ok(self) -> bool:
        """True only for a started process that exited 0 with all of its output kept."""
        return (
            self.returncode == 0
            and not self.timed_out
            and not self.truncated
            and not self.incomplete
        )


class SiblingOutputError(ValueError):
    """A sibling tool's output was not the JSON object the caller needs."""


# ``run`` below never gives a child the caller's terminal; ``spawn_pty`` (further down)
# gives a child a pseudo-terminal the caller owns, which is what the test harness uses;
# ``start_interactive`` gives a child the human's own terminal (the editor, issue #30).
def run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    stdin: str | None = None,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
    forward_signals: Sequence[int] = (),
    ignore_signals: Sequence[int] = (),
    cancel: threading.Event | None = None,
) -> GatewayResult:
    """Run ``argv`` without a shell and return its outcome; never raise on failure.

    ``env`` is required and replaces the environment completely: the caller builds
    it (there is no way to inherit its own, so no credential travels by default).
    A bare program name (no ``/``) is looked up only in the absolute directories of
    ``env["PATH"]``; with no ``PATH``, an empty one, or only relative entries the
    program is ``not_found``. The lookup never falls back to the default path and
    never searches ``cwd``.

    ``stdin`` is written as UTF-8 text; ``None`` gives the child a closed stdin
    (never the caller's terminal). The child runs in a new session, so its process
    group is its own. On ``timeout``, and after every normal exit (a grandchild may
    still hold the pipes), the group this call created is killed while the leader is
    still unreaped, so its group id cannot have been recycled (where ``os.waitid``
    is missing the leader is reaped first, a documented weaker order); on a timeout
    ``timed_out`` is set and the output read so far is returned. An exception that
    interrupts the wait kills the group and propagates. Output is decoded as UTF-8
    with invalid bytes replaced and is capped at ``max_output`` bytes per stream.

    ``forward_signals`` and ``ignore_signals`` are for a long call the caller does not want to
    abandon (the draft session launch). While the child runs, each forwarded signal is sent to
    the child's process group (the call goes on waiting for it) and each ignored one is dropped;
    the caller's handlers come back afterwards, on every exit (a signal held for a child that never
    started is then re-raised to the caller). An ignored signal gets a no-op handler, not SIG_IGN,
    so the child does not inherit it as ignored across the exec. They take effect only in the
    main thread, and only for a child that started.

    ``cancel`` is for a call that runs on a worker thread (an async hook): once the event is set
    the call ends as if the timeout had run out (the group is killed, ``timed_out`` is set).
    """
    args = tuple(argv)
    if not args:
        raise ValueError("argv must not be empty")
    if not all(isinstance(a, str) for a in args):
        raise TypeError("argv must contain only strings")
    if env is None:
        raise TypeError("env is required: build an explicit environment (None is not accepted)")
    env_map = dict(env)

    early = _start_failure(args, env_map, cwd)
    if isinstance(early, GatewayResult):
        return early
    program = early

    # The routing is installed before the child exists, so a routed signal that arrives at any
    # point is handled by it (held until the child is known) and never by the caller's own
    # handler or the default action. (Blocking the signals instead would be inherited by the
    # child across the exec.)
    router = _SignalRouter(forward_signals, ignore_signals)
    router.install()
    proc: subprocess.Popen[bytes] | None = None
    timed_out = False
    try:
        try:
            proc = subprocess.Popen(
                args,
                executable=program,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env_map,
                cwd=None if cwd is None else Path(cwd),
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return GatewayResult(
                args,
                None,
                "",
                f"{args[0]}: {exc.strerror or 'not found'}",
                not_found=True,
                forwarded_signal=router.forwarded,
            )
        except ValueError as exc:  # for example an environment name containing "="
            return GatewayResult(
                args,
                None,
                "",
                f"{args[0]}: cannot start: {exc}",
                forwarded_signal=router.forwarded,
            )
        except OSError as exc:
            return GatewayResult(
                args,
                None,
                "",
                f"{args[0]}: {exc.strerror or exc}",
                forwarded_signal=router.forwarded,
            )

        router.attach(proc)
        out = _Capture(proc.stdout, max_output)
        err = _Capture(proc.stderr, max_output)
        threads = [out.start(), err.start()]
        if stdin is not None:
            threads.append(_start(_feed, proc.stdin, stdin.encode("utf-8", "replace")))

        if _HAS_WAITID:
            # Wait for the leader without reaping it: an exited, unreaped leader is a
            # zombie that keeps its pid, and so the group id, reserved. The group is killed
            # before the reap, so ``killpg`` can never reach a recycled group.
            timed_out = not _wait_unreaped(proc.pid, timeout, cancel)
            _kill_group(proc.pid)
            router.done = True  # from here a forwarded signal must not reach the group
            proc.wait()
        else:
            # Fallback (no ``os.waitid``, for example macOS): the leader is reaped before the
            # group is killed, so the group id is no longer reserved then; the window is tiny
            # and the group is one this call created (the documented weaker order). The reap
            # and ``done`` are made atomic against the forwarded signals by blocking them
            # around each poll, so the forwarder cannot killpg a recycled group in between.
            timed_out = not router.wait_reaping(proc, timeout, cancel)
            if timed_out:
                _kill_group(proc.pid)
                router.done = True
                proc.wait()
            else:
                _kill_group(proc.pid)
    except BaseException:
        # Signal the group only while the leader is unreaped (its pid is still reserved).
        if proc is not None and proc.returncode is None:
            _kill_group(proc.pid)
            router.done = True
            proc.wait()
        raise
    finally:
        router.restore()
        router.redeliver()

    deadline = time.monotonic() + _JOIN_GRACE
    for t in threads:
        t.join(max(deadline - time.monotonic(), 0.0))
    incomplete = any(t.is_alive() for t in threads)

    return GatewayResult(
        args,
        None if timed_out else proc.returncode,
        out.text(),
        err.text(),
        timed_out=timed_out,
        truncated=out.truncated or err.truncated,
        incomplete=incomplete,
        forwarded_signal=router.forwarded,
    )


def _drop(_signum: int, _frame: object) -> None:
    """Handler for an ignored signal: unlike SIG_IGN it resets to the default on exec."""


class _SignalRouter:
    """The signal handling of one :func:`run` call (forwarded and ignored signals).

    Active only in the main thread and only when a signal is named. :meth:`install` is first (it
    undoes itself when it fails half-way), :meth:`attach` hands over the child once it exists
    (signals that arrived before are sent then), :attr:`done` is set before the leader is reaped
    (from then the group id may be recycled, so no signal is sent) and :meth:`restore` puts the
    caller's handlers back; it is safe to call more than once.
    """

    def __init__(self, forward: Sequence[int], ignore: Sequence[int]) -> None:
        self._forward = tuple(forward)
        self._ignore = tuple(ignore)
        self._active = bool(self._forward or self._ignore) and (
            threading.current_thread() is threading.main_thread()
        )
        self._previous: list[tuple[int, Any]] = []
        self._held: list[int] = []
        self._proc: subprocess.Popen[bytes] | None = None
        self.done = False
        self.forwarded: int | None = None

    def install(self) -> None:
        if not self._active:
            return
        try:
            for sig in self._forward:
                self._previous.append((sig, signal.signal(sig, self._handle)))
            for sig in self._ignore:
                # A no-op handler, not SIG_IGN: an ignored disposition would survive the exec
                # and the child (and its whole tree) would start with the signal ignored.
                self._previous.append((sig, signal.signal(sig, _drop)))
        except BaseException:
            self.restore()
            raise

    def attach(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        while True:
            try:
                signum = self._held.pop(0)
            except IndexError:
                break
            self._send(signum)

    def wait_reaping(
        self,
        proc: subprocess.Popen[bytes],
        timeout: float | None,
        cancel: threading.Event | None = None,
    ) -> bool:
        """Wait for the leader (reaping it) with ``done`` set atomically; False on a timeout."""
        if not hasattr(signal, "pthread_sigmask") or not self._forward or not self._active:
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                left = None if deadline is None else max(deadline - time.monotonic(), 0.0)
                step = left if cancel is None else min(0.05, left if left is not None else 0.05)
                try:
                    proc.wait(timeout=step)
                except subprocess.TimeoutExpired:
                    if cancel is None or cancel.is_set():
                        return False
                    if deadline is not None and time.monotonic() >= deadline:
                        return False
                    continue
                self.done = True
                return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            old = signal.pthread_sigmask(signal.SIG_BLOCK, self._forward)
            try:
                if proc.poll() is not None:
                    self.done = True  # still blocked: a pending signal sees ``done``
                    return True
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, old)
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if cancel is not None and cancel.is_set():
                return False
            time.sleep(0.01)

    def redeliver(self) -> None:
        """Hand signals held for a child that never started to the caller's own handlers."""
        held, self._held = self._held, []
        for signum in held:
            signal.raise_signal(signum)

    def restore(self) -> None:
        previous, self._previous = self._previous, []
        for sig, handler in reversed(previous):
            signal.signal(sig, handler)

    def _handle(self, signum: int, _frame: object) -> None:
        if self.forwarded is None:
            self.forwarded = signum
        if self._proc is None:
            self._held.append(signum)
        else:
            self._send(signum)

    def _send(self, signum: int) -> None:
        proc = self._proc
        if proc is None or self.done or proc.returncode is not None:
            return  # the leader is (about to be) reaped: its group id may be recycled
        _signal_group(proc.pid, signum)


def _start_failure(
    args: tuple[str, ...], env: dict[str, str], cwd: str | os.PathLike[str] | None
) -> GatewayResult | str:
    """A result for a call that cannot start, else the program path to execute."""

    def fail(message: str, *, not_found: bool = False) -> GatewayResult:
        return GatewayResult(args, None, "", message, not_found=not_found)

    strings = [*args, *env.keys(), *env.values()]
    if cwd is not None:
        try:
            strings.append(os.fspath(cwd))
        except TypeError:
            raise TypeError("cwd must be a path or None") from None
    if not all(isinstance(x, str) for x in strings):
        raise TypeError("argv, env and cwd must contain only strings")
    if any("\0" in x for x in strings):
        return fail("cannot start: embedded NUL byte in argv, env or cwd")
    if cwd is not None and not os.path.isdir(cwd):
        return fail(f"cwd {os.fspath(cwd)!r} is not a directory")
    if "/" in args[0]:
        return args[0]
    found = _which(args[0], env.get("PATH", ""))
    if found is None:
        return fail(f"{args[0]}: not found on the PATH given in env", not_found=True)
    return found


def _which(name: str, path: str) -> str | None:
    """``name`` in the absolute directories of ``path`` only (never the cwd, never defpath)."""
    absolute = os.pathsep.join(d for d in path.split(os.pathsep) if d and os.path.isabs(d))
    if not absolute:
        return None
    return shutil.which(name, path=absolute)


def parse_sibling_json(text: str, *, required: Sequence[str] = ()) -> dict[str, Any]:
    """Parse a sibling tool's stdout as one JSON object, tolerantly.

    Unknown keys are kept and ignored. Raises :class:`SiblingOutputError` for
    empty or invalid JSON, anything but an object, duplicate keys, non-finite
    numbers (``NaN``, ``Infinity`` and floats that overflow to infinity), a lone
    surrogate code point in any key or string, nesting deeper than
    :data:`MAX_JSON_DEPTH` levels, and a missing ``required`` key (a key present
    with ``null`` counts as present; the pinned schemas decide nullability).
    """

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise SiblingOutputError(f"duplicate key {k!r} in sibling output")
            obj[k] = v
        return obj

    def no_constants(name: str) -> Any:
        raise SiblingOutputError(f"non-finite number {name} in sibling output")

    def finite_float(literal: str) -> float:
        number = float(literal)
        if not math.isfinite(number):
            raise SiblingOutputError(f"non-finite number {literal} in sibling output")
        return number

    try:
        value = json.loads(
            text,
            object_pairs_hook=no_duplicates,
            parse_constant=no_constants,
            parse_float=finite_float,
        )
    except SiblingOutputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SiblingOutputError(f"sibling output is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise SiblingOutputError("sibling output is not a JSON object")
    _check_shape(value)
    obj: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    missing = [k for k in required if k not in obj]
    if missing:
        raise SiblingOutputError(f"sibling output lacks required key(s): {', '.join(missing)}")
    return obj


def _check_shape(root: Any) -> None:
    """Reject nesting beyond :data:`MAX_JSON_DEPTH` and surrogate code points (iteratively)."""
    stack: list[tuple[Any, int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, str):
            if _SURROGATE.search(node):
                raise SiblingOutputError("lone surrogate in sibling output")
        elif isinstance(node, dict):
            if depth > MAX_JSON_DEPTH:
                raise SiblingOutputError(f"sibling output nests deeper than {MAX_JSON_DEPTH}")
            for k, v in node.items():  # pyright: ignore[reportUnknownVariableType]
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(node, list):
            if depth > MAX_JSON_DEPTH:
                raise SiblingOutputError(f"sibling output nests deeper than {MAX_JSON_DEPTH}")
            stack.extend((v, depth + 1) for v in node)  # pyright: ignore[reportUnknownVariableType]


class _Capture:
    """Reads one pipe to EOF on a thread, keeping at most ``cap`` bytes."""

    def __init__(self, pipe: IO[bytes] | None, cap: int) -> None:
        self._pipe = pipe
        self._cap = max(cap, 0)
        self._buf = bytearray()
        self.truncated = False

    def start(self) -> threading.Thread:
        return _start(self._pump)

    def _pump(self) -> None:
        if self._pipe is None:
            return
        with self._pipe:
            while chunk := self._pipe.read1(65536):  # pyright: ignore[reportAttributeAccessIssue]
                room = self._cap - len(self._buf)
                if len(chunk) > room:
                    self.truncated = True
                    chunk = chunk[: max(room, 0)]
                self._buf += chunk

    def text(self) -> str:
        return bytes(self._buf).decode("utf-8", "replace")


def _start(target: Any, *args: Any) -> threading.Thread:
    t = threading.Thread(target=target, args=args, daemon=True)
    t.start()
    return t


def _feed(pipe: IO[bytes] | None, data: bytes) -> None:
    if pipe is None:
        return
    try:
        pipe.write(data)
    except OSError:  # the child closed its stdin early (BrokenPipeError is an OSError)
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


_HAS_WAITID = hasattr(os, "waitid")


def _wait_unreaped(pid: int, timeout: float | None, cancel: threading.Event | None = None) -> bool:
    """Wait until child ``pid`` has exited, without reaping it; False when ``timeout`` ran out
    or ``cancel`` was set."""
    flags = os.WEXITED | os.WNOWAIT
    if timeout is None and cancel is None:
        os.waitid(os.P_PID, pid, flags)
        return True
    deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
    while True:
        if os.waitid(os.P_PID, pid, flags | os.WNOHANG) is not None:
            return True
        if cancel is not None and cancel.is_set():
            return False
        remaining = 0.01 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))


def _kill_group(pid: int) -> None:
    """Kill the process group this module created for ``pid`` (its session leader)."""
    _signal_group(pid, signal.SIGKILL)


def _signal_group(pid: int, sig: int) -> None:
    """Signal the process group this module created for ``pid`` (its session leader)."""
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class PtyStartError(OSError):
    """:func:`spawn_pty` could not start the program (the message says why)."""


class PtyCloseError(RuntimeError):
    """:meth:`PtyProcess.close` closed the master end but the leader is still not reaped."""


def _wait_fd(fd: int, event: int, timeout: float) -> bool:
    """True when ``fd`` is ready for ``event`` within ``timeout`` (no descriptor-number limit)."""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, event)
        return bool(selector.select(max(timeout, 0.0)))


class PtyProcess:
    """A child whose stdin, stdout, stderr and controlling terminal are one pseudo-terminal.

    Made by :func:`spawn_pty`. The child leads its own session and process group, so
    ``/dev/tty`` in the child is this pseudo-terminal. Every wait is bounded: there is
    no call that blocks without a timeout. Signals go only to the process group this
    object created, and only while its leader is unreaped (so the group id cannot have
    been recycled). :meth:`close` is idempotent, kills that group, reaps the leader and
    closes the master end; use the object as a context manager so a failing caller
    cannot leak either.

    A descendant that leaves the group (a grandchild that calls ``setsid``) is out of
    reach: the gateway signals only a process group it created and never scans for
    processes. Calls from several threads are serialized by one lock. :meth:`close`
    holds that lock while it reaps, so a concurrent :meth:`wait` or :meth:`send_signal`
    can overrun its timeout by up to the join grace (5 seconds) when the leader does not
    die after SIGKILL.
    """

    def __init__(self, proc: subprocess.Popen[bytes], master_fd: int) -> None:
        self._proc = proc
        self._fd: int | None = master_fd
        self._lock = threading.Lock()
        self.pid = proc.pid
        self.returncode: int | None = None

    def __enter__(self) -> PtyProcess:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._fd is None

    def _master(self) -> int:
        fd = self._fd
        if fd is None:
            raise ValueError("the pseudo-terminal is closed")
        return fd

    def read(self, timeout: float) -> bytes:
        """Up to 64 KiB the child wrote; ``b""`` at the end of output; ``TimeoutError`` if none."""
        fd = self._master()
        if not _wait_fd(fd, selectors.EVENT_READ, timeout):
            raise TimeoutError(f"no output within {timeout} seconds")
        try:
            return os.read(fd, 65536)
        except BlockingIOError:
            raise TimeoutError(f"no output within {timeout} seconds") from None
        except OSError as exc:
            if exc.errno == errno.EIO:  # Linux: every slave end is closed
                return b""
            raise

    def write(self, data: bytes, timeout: float = 5.0) -> None:
        """Send ``data`` as typed input.

        Raises ``TimeoutError`` when the terminal does not accept input in time (raw
        mode, or whenever the write would block) and ``BrokenPipeError`` once the child
        has exited. In canonical (line) mode the kernel silently drops input beyond about
        4095 bytes on one line; that is not an error here.
        """
        fd = self._master()
        deadline = time.monotonic() + timeout
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if not _wait_fd(fd, selectors.EVENT_WRITE, remaining):
                raise TimeoutError("the terminal did not accept input in time")
            try:
                view = view[os.write(fd, view) :]
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno == errno.EIO:
                    raise BrokenPipeError("pty child has exited") from None
                raise

    def resize(self, rows: int, cols: int) -> None:
        """Set the window size; the kernel sends SIGWINCH to the child's foreground group."""
        _set_window_size(self._master(), rows, cols)

    def send_signal(self, sig: int) -> bool:
        """Signal the child's process group; False when the leader is already reaped."""
        with self._lock:
            if self.returncode is not None:
                return False
            _signal_group(self.pid, sig)
            return True

    def wait(self, timeout: float) -> bool:
        """True once the child has exited (its group is then killed and the leader reaped).

        The group is killed before the leader is reaped, so an exit status exists only
        after the whole session is over. The lock is held for each check, not across the
        wait, so this call does not block :meth:`close` or :meth:`send_signal`. It can
        itself overrun ``timeout`` by up to the join grace (5 seconds) while a concurrent
        :meth:`close` holds the lock reaping a leader that does not die after SIGKILL.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            with self._lock:
                if self.returncode is not None:
                    return True
                if self._exited():
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    def _exited(self) -> bool:
        """With the lock held: reap the leader if it has exited, killing the group first."""
        if _HAS_WAITID:
            if os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                return False
            _kill_group(self.pid)
            self.returncode = self._proc.wait()
            return True
        status = self._proc.poll()
        if status is None:
            return False
        self.returncode = status
        _kill_group(self.pid)
        return True

    def close(self) -> None:
        """Kill the group, reap the leader, close the master end; safe to call twice.

        The master end is closed even when the leader cannot be reaped within
        ``_JOIN_GRACE`` seconds of the kill (uninterruptible); then :class:`PtyCloseError`
        names the pid. The check, the kill and the reap happen under one lock, so
        concurrent calls of :meth:`wait`, :meth:`send_signal` and ``close`` cannot
        signal a recycled group or reap twice. The lock is held across the reap, so a
        concurrent :meth:`wait` or :meth:`send_signal` can block up to the join grace
        (5 seconds) while a leader that does not die after SIGKILL is waited for.
        """
        stuck = False
        with self._lock:
            if self.returncode is None:
                _kill_group(self.pid)
                try:
                    self.returncode = self._proc.wait(timeout=_JOIN_GRACE)
                except subprocess.TimeoutExpired:
                    stuck = True
            if self._fd is not None:
                fd, self._fd = self._fd, None
                try:
                    os.close(fd)
                except OSError:
                    pass
        if stuck:
            raise PtyCloseError(
                f"pid {self.pid} was still alive {_JOIN_GRACE} seconds after SIGKILL "
                "(the master end is closed)"
            )


def spawn_pty(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    rows: int = 24,
    cols: int = 80,
    cwd: str | os.PathLike[str] | None = None,
) -> PtyProcess:
    """Start ``argv`` (no shell) with a pseudo-terminal of ``rows`` by ``cols`` as its terminal.

    The program lookup, the explicit ``env`` and the ``cwd`` check are those of
    :func:`run`. The child gets a new session whose controlling terminal is the
    pseudo-terminal, so its ``/dev/tty`` opens; the caller reads and writes the master
    end through the returned :class:`PtyProcess`. Raises :class:`PtyStartError` when the
    program cannot be started.

    :meth:`PtyProcess.wait` kills the group before it reaps the leader, so an exit
    status is available only after the session is over. A grandchild that leaves the
    group with ``setsid`` survives :meth:`PtyProcess.close`; test children must not do
    that.

    The child runs ``preexec_fn`` after the fork, which Python documents as unsafe in a
    multithreaded parent (the gateway starts reader threads in :func:`run`, and the lease
    holder runs a renewal thread). The function makes one call, ``fcntl.ioctl`` with
    ``TIOCSCTTY`` on descriptor 0 (``setsid`` is done by ``Popen`` before it, and
    ``os.login_tty`` would need the child too, so there is no better route). The caller
    must not hold a lock another thread needs at the moment of the fork.
    """
    args = tuple(argv)
    if not args:
        raise ValueError("argv must not be empty")
    if not all(isinstance(a, str) for a in args):
        raise TypeError("argv must contain only strings")
    if env is None:
        raise TypeError("env is required: build an explicit environment (None is not accepted)")
    early = _start_failure(args, dict(env), cwd)
    if isinstance(early, GatewayResult):
        raise PtyStartError(early.stderr)
    master, slave = os.openpty()
    proc: subprocess.Popen[bytes] | None = None
    try:
        _set_window_size(master, rows, cols)
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        try:
            # The child runs only the ioctl below between fork and exec (see the docstring).
            proc = subprocess.Popen(
                args,
                executable=early,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=dict(env),
                cwd=None if cwd is None else Path(cwd),
                start_new_session=True,
                preexec_fn=_take_controlling_terminal,  # noqa: PLW1509 (runs after setsid)
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise PtyStartError(f"{args[0]}: cannot start: {exc}") from exc
        return PtyProcess(proc, master)
    except BaseException:
        if proc is not None and proc.returncode is None:
            _kill_group(proc.pid)  # the leader is unreaped, so the group id is still ours
            proc.wait()
        os.close(master)
        raise
    finally:
        os.close(slave)


def _take_controlling_terminal() -> None:
    """In the child, after ``setsid``: make descriptor 0 (the pseudo-terminal) its terminal."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _set_window_size(fd: int, rows: int, cols: int) -> None:
    if not (0 < rows < 65536 and 0 < cols < 65536):
        raise ValueError("rows and cols must be between 1 and 65535")
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class InteractiveStartError(OSError):
    """:func:`start_interactive` could not start the program (the message says why)."""


class InteractiveProcess:
    """A child that owns the human's terminal while it runs (made by :func:`start_interactive`).

    The child leads its own process group and shares the caller's session, so its
    ``/dev/tty`` is the human's terminal. That group is the terminal's foreground group
    from the start until the child is over (:meth:`close` hands the terminal back), so
    the child can read the keyboard and its Ctrl-C reaches it and never the caller.
    Every wait is bounded. Signals go only to the process group this object created, and
    only while its leader is unreaped (so the group id cannot have been recycled). A
    descendant that leaves the group with ``setsid`` is out of reach. A child that
    stops itself (Ctrl-Z) is continued by :meth:`wait`: there is no shell to resume it.
    """

    def __init__(self, proc: subprocess.Popen[bytes], tty_fd: int) -> None:
        self._proc = proc
        self._tty_fd = tty_fd
        self._lock = threading.Lock()
        self._given_back = False
        self.pid = proc.pid
        self.returncode: int | None = None

    def send_signal(self, sig: int) -> bool:
        """Signal the child's process group; False when the leader is already reaped."""
        with self._lock:
            if self.returncode is not None:
                return False
            _signal_group(self.pid, sig)
            return True

    def wait(self, timeout: float) -> bool:
        """True once the child has exited (its group is then killed, the leader reaped).

        Returns after at most ``timeout`` seconds (one check when it is 0), so a caller
        can poll between handling its own signals. The terminal goes back to the caller's
        group as soon as the child is over.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            with self._lock:
                if self.returncode is not None or self._exited():
                    self._take_terminal_back()
                    return True
                self._resume_if_stopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    def _exited(self) -> bool:
        """With the lock held: reap the leader if it has exited, killing the group first."""
        if _HAS_WAITID:
            if os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                return False
            _kill_group(self.pid)
            self.returncode = self._proc.wait()
            return True
        status = self._proc.poll()
        if status is None:
            return False
        self.returncode = status
        _kill_group(self.pid)
        return True

    def _resume_if_stopped(self) -> None:
        """With the lock held: if the leader stopped itself (Ctrl-Z), continue the group.

        There is no shell to resume it, so a stop would hang the caller and the terminal.
        Without ``waitid`` (no stop report) the stop goes unnoticed.
        """
        if not _HAS_WAITID:
            return
        try:
            stopped = os.waitid(os.P_PID, self.pid, os.WSTOPPED | os.WNOHANG)
        except ChildProcessError:
            return
        if stopped is not None:
            _signal_group(self.pid, signal.SIGCONT)

    def close(self) -> None:
        """Kill the group, reap the leader and hand the terminal back; safe to call twice."""
        stuck = False
        with self._lock:
            if self.returncode is None:
                _kill_group(self.pid)
                try:
                    self.returncode = self._proc.wait(timeout=_JOIN_GRACE)
                except subprocess.TimeoutExpired:
                    stuck = True
            self._take_terminal_back()
        if stuck:
            raise PtyCloseError(
                f"pid {self.pid} was still alive {_JOIN_GRACE} seconds after SIGKILL"
            )

    def _take_terminal_back(self) -> None:
        if not self._given_back:
            self._given_back = True
            _set_foreground_group(self._tty_fd, os.getpgrp())


def start_interactive(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    tty_fd: int,
    cwd: str | os.PathLike[str] | None = None,
) -> InteractiveProcess:
    """Start ``argv`` (no shell) with the terminal open on ``tty_fd`` as stdin, stdout and stderr.

    The program lookup, the explicit ``env`` and the ``cwd`` check are those of
    :func:`run`. The child gets its own process group (``process_group=0``, done by
    ``Popen`` in C before the exec, so no Python code runs in the forked child and a lock
    held by another thread, such as the lease renewal thread, cannot deadlock it) but stays
    in the caller's session, so it keeps the controlling terminal. The group is made the
    terminal's foreground group right after the start; if the child touched the terminal in
    the few instructions before that, the kernel stopped it (SIGTTIN or SIGTTOU) and the
    SIGCONT sent after the hand-over resumes it. Raises :class:`InteractiveStartError` when
    the program cannot be started or the terminal cannot be handed over.
    """
    args = tuple(argv)
    if not args:
        raise ValueError("argv must not be empty")
    if not all(isinstance(a, str) for a in args):
        raise TypeError("argv must contain only strings")
    if env is None:
        raise TypeError("env is required: build an explicit environment (None is not accepted)")
    early = _start_failure(args, dict(env), cwd)
    if isinstance(early, GatewayResult):
        raise InteractiveStartError(early.stderr)
    try:
        proc = subprocess.Popen(
            args,
            executable=early,
            stdin=tty_fd,
            stdout=tty_fd,
            stderr=tty_fd,
            env=dict(env),
            cwd=None if cwd is None else Path(cwd),
            process_group=0,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise InteractiveStartError(f"{args[0]}: cannot start: {exc}") from exc
    try:
        _set_foreground_group(tty_fd, proc.pid, strict=True)
        _signal_group(proc.pid, signal.SIGCONT)
    except BaseException as exc:
        _set_foreground_group(tty_fd, os.getpgrp())  # never leave the terminal with a dead group
        _kill_group(proc.pid)  # the leader is unreaped, so the group id is still ours
        proc.wait()
        if isinstance(exc, OSError):
            raise InteractiveStartError(f"{args[0]}: cannot take the terminal: {exc}") from exc
        raise
    return InteractiveProcess(proc, tty_fd)


def _set_foreground_group(tty_fd: int, pgid: int, *, strict: bool = False) -> None:
    """Make ``pgid`` the terminal's foreground group (SIGTTOU blocked: the caller may not be)."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        try:
            os.tcsetpgrp(tty_fd, pgid)
        except OSError:
            if strict:
                raise
        finally:
            _drop_pending_sigttou(old)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _drop_pending_sigttou(old_mask: set[signal.Signals] | set[int]) -> None:
    """Discard a SIGTTOU that arrived while it was blocked (it would stop us at the unblock)."""
    if signal.SIGTTOU in old_mask:
        return  # it was blocked before we started: the caller's own business
    if hasattr(signal, "sigtimedwait"):
        signal.sigtimedwait({signal.SIGTTOU}, 0)
    elif signal.SIGTTOU in signal.sigpending() and threading.current_thread() is (
        threading.main_thread()
    ):
        # No sigtimedwait (macOS): ignoring a signal discards it when it is pending.
        previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        signal.signal(signal.SIGTTOU, signal.SIG_DFL if previous is None else previous)
