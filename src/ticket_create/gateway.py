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
* :func:`parse_sibling_json` reads a sibling tool's JSON output tolerantly:
  unknown keys are ignored and a missing required key is a failure
  (:class:`SiblingOutputError`).

Untrusted or agent-generated text must travel in files or ``stdin``, never in
``argv`` or ``env`` (CLAUDE.md); the gateway does not inspect either.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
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
    """

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    not_found: bool = False
    truncated: bool = False
    incomplete: bool = False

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


# todo(#17): the interactive editor and the review screen (#30) need a program that
# talks to the human's terminal. Add that entry point here, in the gateway (an
# inherited-tty call with no pipes), so the no-subprocess-outside-gateway test keeps
# holding. ``run`` below never gives a child the caller's terminal.
def run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    stdin: str | None = None,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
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
            args, None, "", f"{args[0]}: {exc.strerror or 'not found'}", not_found=True
        )
    except ValueError as exc:  # for example an environment name containing "="
        return GatewayResult(args, None, "", f"{args[0]}: cannot start: {exc}")
    except OSError as exc:
        return GatewayResult(args, None, "", f"{args[0]}: {exc.strerror or exc}")

    out = _Capture(proc.stdout, max_output)
    err = _Capture(proc.stderr, max_output)
    threads = [out.start(), err.start()]
    if stdin is not None:
        threads.append(_start(_feed, proc.stdin, stdin.encode("utf-8", "replace")))

    timed_out = False
    try:
        if _HAS_WAITID:
            # Wait for the leader without reaping it: an exited, unreaped leader is a
            # zombie that keeps its pid, and so the group id, reserved. The group is killed
            # before the reap, so ``killpg`` can never reach a recycled group.
            timed_out = not _wait_unreaped(proc.pid, timeout)
            _kill_group(proc.pid)
            proc.wait()
        else:
            # Fallback (no ``os.waitid``, for example macOS): ``wait`` reaps the leader, so
            # the group id is no longer reserved when it is killed. The window is tiny and
            # the group is one this call created; it is the documented weaker order.
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc.pid)
                proc.wait()
            else:
                _kill_group(proc.pid)
    except BaseException:
        # Signal the group only while the leader is unreaped (its pid is still reserved).
        if proc.returncode is None:
            _kill_group(proc.pid)
            proc.wait()
        raise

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
    )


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


def _wait_unreaped(pid: int, timeout: float | None) -> bool:
    """Wait until child ``pid`` has exited, without reaping it; False when ``timeout`` ran out."""
    flags = os.WEXITED | os.WNOWAIT
    if timeout is None:
        os.waitid(os.P_PID, pid, flags)
        return True
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        if os.waitid(os.P_PID, pid, flags | os.WNOHANG) is not None:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))


def _kill_group(pid: int) -> None:
    """Kill the process group this module created for ``pid`` (its session leader)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
