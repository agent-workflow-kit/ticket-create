"""Single boundary for subprocess (and, later, HTTP) calls made by ticket-create.

Every external call goes through this module so tests can substitute fakes
(see design guide §14; the fakes live in ``tests/fakebin/``). A test fails when
any other module under ``src/`` imports ``subprocess`` or starts a process.

The API is deliberately small:

* :func:`run` starts one program as an argv list (never through a shell), waits
  for it and returns a :class:`GatewayResult`. It never raises on a non-zero
  exit, a timeout, a missing program or bad output bytes; the caller reads the
  result. It raises only for a programming error (an empty or non-string argv).
* :func:`parse_sibling_json` reads a sibling tool's JSON output tolerantly:
  unknown keys are ignored and a missing required key is a failure
  (:class:`SiblingOutputError`).

Untrusted or agent-generated text must travel in files or ``stdin``, never in
``argv`` or ``env`` (CLAUDE.md); the gateway does not inspect either.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

DEFAULT_MAX_OUTPUT = 16 * 1024 * 1024
"""Bytes kept per output stream; the rest is read and discarded, and ``truncated`` is set."""

_JOIN_GRACE = 5.0


@dataclass(frozen=True)
class GatewayResult:
    """What one call produced.

    ``returncode`` is the exit status; it is negative when the process was ended
    by a signal and ``None`` when no exit status exists (the program could not be
    started, or the call timed out and the process group was killed).
    """

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    not_found: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        """True only for a started, finished process that exited 0."""
        return self.returncode == 0 and not self.timed_out


class SiblingOutputError(ValueError):
    """A sibling tool's output was not the JSON object the caller needs."""


def run(
    argv: Sequence[str],
    *,
    stdin: str | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
) -> GatewayResult:
    """Run ``argv`` without a shell and return its outcome; never raise on failure.

    ``stdin`` is written as UTF-8 text; ``None`` gives the child a closed stdin
    (never the caller's terminal). ``env`` replaces the environment completely
    (``None`` inherits the caller's). On ``timeout`` the child's whole process
    group, which this call created, is killed and ``timed_out`` is set; the
    output read so far is returned. Output is decoded as UTF-8 with invalid
    bytes replaced and is capped at ``max_output`` bytes per stream.
    """
    args = tuple(argv)
    if not args:
        raise ValueError("argv must not be empty")
    if not all(isinstance(a, str) for a in args):
        raise TypeError("argv must contain only strings")

    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=None if env is None else dict(env),
            cwd=None if cwd is None else Path(cwd),
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return GatewayResult(
            args, None, "", f"{args[0]}: {exc.strerror or 'not found'}", not_found=True
        )
    except OSError as exc:
        return GatewayResult(args, None, "", f"{args[0]}: {exc.strerror or exc}")

    out = _Capture(proc.stdout, max_output)
    err = _Capture(proc.stderr, max_output)
    threads = [out.start(), err.start()]
    if stdin is not None:
        threads.append(_start(_feed, proc.stdin, stdin.encode("utf-8", "replace")))

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc.pid)
        proc.wait()
    finally:
        for t in threads:
            t.join(_JOIN_GRACE)

    return GatewayResult(
        args,
        None if timed_out else proc.returncode,
        out.text(),
        err.text(),
        timed_out=timed_out,
        truncated=out.truncated or err.truncated,
    )


def parse_sibling_json(text: str, *, required: Sequence[str] = ()) -> dict[str, Any]:
    """Parse a sibling tool's stdout as one JSON object, tolerantly.

    Unknown keys are kept and ignored. Raises :class:`SiblingOutputError` for
    empty or invalid JSON, anything but an object, duplicate keys, non-finite
    numbers, and a missing ``required`` key (a key present with ``null`` counts
    as present; the pinned schemas decide nullability).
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

    try:
        value = json.loads(text, object_pairs_hook=no_duplicates, parse_constant=no_constants)
    except SiblingOutputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SiblingOutputError(f"sibling output is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise SiblingOutputError("sibling output is not a JSON object")
    obj: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    missing = [k for k in required if k not in obj]
    if missing:
        raise SiblingOutputError(f"sibling output lacks required key(s): {', '.join(missing)}")
    return obj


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


def _kill_group(pid: int) -> None:
    """Kill the process group this module created for ``pid`` (its session leader)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
