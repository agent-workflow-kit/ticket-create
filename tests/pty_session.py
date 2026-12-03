"""Drive a program on a pseudo-terminal and read the screen a real terminal would show.

The harness for the terminal tests (issue #17; the prompt, the editor wrapper and the
review screen reuse it). :func:`launch` starts a program through the gateway
(``gateway.spawn_pty``, the one place that starts processes) with ``/dev/tty`` bound to
a pseudo-terminal of a chosen size, and returns a :class:`PtySession`:

* :meth:`PtySession.wait_for` waits for screen content, never for time: every wait has
  a deadline and fails with the screen in the message (:class:`ScreenTimeout`);
* :meth:`~PtySession.send`, :meth:`~PtySession.line`, :meth:`~PtySession.paste`,
  :meth:`~PtySession.eof`, :meth:`~PtySession.interrupt` and
  :meth:`~PtySession.send_signal` are the keys and signals a human or the system sends;
* :meth:`~PtySession.resize` changes the size (the child gets SIGWINCH and the emulated
  screen is resized too);
* :meth:`~PtySession.wait_exit` returns the exit status once the output is drained.

Input sent before the program asks for it is queued by the kernel, so typed-ahead input
is simply a :meth:`~PtySession.send` made before the prompt is on the screen.

Teardown is :meth:`PtySession.close` (also the context manager exit, and the ``pty``
fixture's finalizer): it kills exactly the process group the gateway created, reaps the
leader and closes the master end, whatever state the test is in.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from ticket_create.gateway import PtyProcess, spawn_pty

from .terminal import Emulator

ENTER = "\r"
ESCAPE = "\x1b"
CTRL_C = "\x03"
CTRL_D = "\x04"
BACKSPACE = "\x7f"
PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"
DEFAULT_TIMEOUT = 10.0
"""Seconds one wait may take; a test passes a smaller value to fail faster."""


class ScreenTimeout(AssertionError):
    """A wait ran out of time; the message carries the screen as the harness saw it."""


def base_env(home: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """An explicit environment: private HOME and XDG directories, no inherited variables."""
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "PATH": "",
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    env.update(extra or {})
    return env


class PtySession:
    """One program on a pseudo-terminal and the emulated screen of its output."""

    def __init__(self, proc: PtyProcess, rows: int, cols: int, timeout: float) -> None:
        self.proc = proc
        self.emulator = Emulator(rows, cols)
        self.timeout = timeout
        self.eof_seen = False
        self.raw = bytearray()
        """Every byte read so far, for a test that checks the raw sequences."""
        self.expect_unhandled = False
        """Set by a test that deliberately prints sequences the emulator does not model."""

    def __enter__(self) -> PtySession:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # reading ------------------------------------------------------------------------

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def lines(self) -> list[str]:
        return self.emulator.lines()

    @property
    def screen(self) -> str:
        return self.emulator.text()

    def dump(self) -> str:
        """The screen framed with its size and cursor, for a failure message."""
        e = self.emulator
        body = "\n".join(f"|{line}" for line in e.lines())
        unhandled = f"\nunhandled: {e.unhandled}" if e.unhandled else ""
        head = f"screen {e.rows}x{e.cols}, cursor {e.cursor}, eof={self.eof_seen}"
        return f"{head}:\n{body}{unhandled}"

    def pump(self, timeout: float) -> bool:
        """Read once into the screen; True when output arrived, False when none did in time."""
        if self.eof_seen:
            return False
        try:
            data = self.proc.read(timeout)
        except TimeoutError:
            return False
        if data == b"":
            self.eof_seen = True
            return False
        self.raw += data
        self.emulator.feed(data)
        return True

    def wait_for(
        self, expected: str | Callable[[Emulator], bool], timeout: float | None = None
    ) -> None:
        """Wait until ``expected`` (text on the screen, or a predicate on it) holds.

        The screen is checked before every read, so content that arrived earlier counts.
        Raises :class:`ScreenTimeout` at the deadline or when the output ends first.
        """
        check = (lambda e: expected in e.text()) if isinstance(expected, str) else expected
        limit = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while not check(self.emulator):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.eof_seen:
                why = "the output ended" if self.eof_seen else f"{limit} seconds passed"
                raise ScreenTimeout(f"waiting for {expected!r}: {why}\n{self.dump()}")
            self.pump(remaining)

    def wait_for_line(self, pattern: str, timeout: float | None = None) -> None:
        """Wait until a screen line above the cursor row matches the regex ``pattern``.

        Text is read in whatever chunks the terminal delivers, so a wait on a prefix such as
        ``"leftover="`` can return before the value after it has arrived. A line above the
        cursor row is complete: its newline has been written.
        """

        def complete(e: Emulator) -> bool:
            return any(re.search(pattern, line) for line in e.lines()[: e.cursor[0]])

        self.wait_for(complete, timeout)

    def wait_exit(self, timeout: float | None = None) -> int:
        """Wait for the program to exit and its output to end; return the exit status."""
        limit = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while not self.proc.wait(0.0):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScreenTimeout(f"the program did not exit in {limit} seconds\n{self.dump()}")
            self.pump(min(remaining, 0.05))
        while not self.eof_seen:  # the group is killed at exit, so the end of output follows
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScreenTimeout(f"the output did not end in {limit} seconds\n{self.dump()}")
            self.pump(remaining)
        assert self.proc.returncode is not None
        return self.proc.returncode

    # sending ------------------------------------------------------------------------

    def send(self, text: str | bytes) -> None:
        """Type ``text`` (UTF-8) in one write; the kernel queues it until the program reads."""
        self.proc.write(text if isinstance(text, bytes) else text.encode())

    def line(self, text: str) -> None:
        """Type ``text`` and the Enter key."""
        self.send(text + ENTER)

    def paste(self, text: str) -> None:
        """Paste ``text`` as a terminal does: bracketed only when the program asked for it."""
        if self.emulator.bracketed_paste:
            self.send(PASTE_START + text + PASTE_END)
        else:
            self.send(text)

    def eof(self) -> None:
        """Press Ctrl-D."""
        self.send(CTRL_D)

    def interrupt(self) -> None:
        """Press Ctrl-C (the terminal turns it into SIGINT when the program left ISIG on)."""
        self.send(CTRL_C)

    def send_signal(self, sig: int) -> None:
        """Signal the program's process group (the one the gateway created)."""
        if not self.proc.send_signal(sig):
            raise ProcessLookupError("the program has already exited and been reaped")

    def resize(self, rows: int, cols: int) -> None:
        """Resize the terminal: the program gets SIGWINCH and the emulated screen follows."""
        self.proc.resize(rows, cols)
        self.emulator.resize(rows, cols)

    def close(self) -> None:
        self.proc.close()


def finalize_sessions(sessions: list[PtySession]) -> None:
    """Close every session (newest first), then fail on a close error or unhandled output.

    Every session is closed even when an earlier one fails. A session whose emulator
    recorded sequences it does not model fails the test unless it set
    :attr:`PtySession.expect_unhandled`.
    """
    problems: list[str] = []
    for session in reversed(sessions):
        try:
            session.close()
        except Exception as exc:  # noqa: BLE001 (every session is closed, then all are reported)
            problems.append(f"closing pid {session.pid} failed: {exc}")
        if session.emulator.unhandled and not session.expect_unhandled:
            problems.append(f"unhandled terminal output: {session.emulator.unhandled[:10]}")
    if problems:
        raise AssertionError("; ".join(problems))


def launch(
    argv: list[str],
    *,
    home: Path,
    rows: int = 24,
    cols: int = 80,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> PtySession:
    """Start ``argv`` on a ``rows`` by ``cols`` pseudo-terminal with an explicit environment.

    ``env`` is added to :func:`base_env` (private HOME and XDG under ``home``, an empty
    PATH, so a program is named by its absolute path). Close the session (or use it as a
    context manager, or take the ``pty`` fixture, which closes it at teardown).
    """
    proc = spawn_pty(argv, env=base_env(home, env), rows=rows, cols=cols, cwd=cwd)
    return PtySession(proc, rows, cols, timeout)
