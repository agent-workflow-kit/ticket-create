"""The human's terminal: presence, the prompt, the restore (interface: Prompt and terminal rules).

``open_tty`` is the presence test (and the way to the terminal); ``terminal_session``
snapshots termios and restores it, with the reset sequence, on every exit; ``prompt``
reads one yes-or-no answer; ``raise_on_signals`` turns SIGINT, SIGHUP and SIGTERM into a
:class:`SignalExit` so every ``finally`` runs. The width rule and the screen belong to
the review screen (issues #31 and #32); this module writes only the text it is given.
"""

from __future__ import annotations

import os
import select
import signal
import termios
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

from .errors import CliError
from .review import normalize_size
from .sanitize import sanitize

PROMPT_LINE_CAP = 64
"""The longest answer line the prompt reads; a longer one declines."""

BRACKETED_PASTE_START = b"\x1b[200~"
_PASTE_ON = "\x1b[?2004h"
_PASTE_OFF = "\x1b[?2004l"

RESET_SEQUENCE = (
    "\x1b[?2004l"  # bracketed paste off
    "\x1b[?9l\x1b[?1000l\x1b[?1002l\x1b[?1003l"  # mouse tracking off
    "\x1b[?1005l\x1b[?1006l\x1b[?1015l"  # mouse encodings off
    "\x1b[?1004l"  # focus reporting off
    "\x1b[?1049l"  # leave the alternate screen
    "\x1b[?25h"  # show the cursor
    "\x1b[?7h"  # autowrap on
)
"""Written to the terminal after every session that may have used it."""

_SIGNAL_CODES = {signal.SIGINT: 130, signal.SIGHUP: 129, signal.SIGTERM: 143}


class SignalExit(BaseException):
    """A SIGINT, SIGHUP or SIGTERM ends the call: exit ``code`` (130, 129 or 143).

    A ``BaseException`` so an ``except Exception`` cannot swallow it; ``finally`` blocks
    (the terminal restore, the lease release) run as it propagates.
    """

    def __init__(self, code: int, signum: int | None = None) -> None:
        super().__init__(f"signal exit {code}")
        self.code = code
        self.signum = signum


def signal_exit(signum: int) -> SignalExit:
    """The :class:`SignalExit` of SIGINT, SIGHUP or SIGTERM (130, 129, 143)."""
    return SignalExit(_SIGNAL_CODES[signal.Signals(signum)], signum)


def deferral_handlers(remember: Callable[[int, FrameType | None], None]) -> dict[int, Any]:
    """Install ``remember`` for SIGINT, SIGHUP and SIGTERM; return the handlers it replaced.

    Main thread only (elsewhere nothing is installed and the result is empty).
    """
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sig: signal.signal(sig, remember) for sig in _SIGNAL_CODES}


def put_back(previous: dict[int, Any]) -> None:
    """Reinstall the handlers :func:`deferral_handlers` returned."""
    for sig, old in previous.items():
        signal.signal(sig, old)


def _raise_signal_exit(signum: int, _frame: FrameType | None) -> None:
    raise SignalExit(_SIGNAL_CODES[signal.Signals(signum)], signum)


def reinstall_raise_on_signals() -> None:
    """Install the :func:`raise_on_signals` handlers again, for code that reset them inside the
    block (an event loop gives SIGINT, SIGHUP and SIGTERM back to the defaults when it closes).

    The enclosing :func:`raise_on_signals` still restores the handlers it saved. Main thread only.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in _SIGNAL_CODES:
        signal.signal(sig, _raise_signal_exit)


@contextmanager
def raise_on_signals() -> Iterator[None]:
    """Install handlers that raise :class:`SignalExit` for SIGINT, SIGHUP and SIGTERM.

    The previous handlers come back on exit. Outside the main thread nothing can be
    installed and the block runs unchanged.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous = {sig: signal.signal(sig, _raise_signal_exit) for sig in _SIGNAL_CODES}
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


@contextmanager
def deferred_signals() -> Iterator[None]:
    """Hold SIGINT, SIGHUP and SIGTERM until the block ends, then raise :class:`SignalExit`.

    For a short cleanup that must run to its end (delete the work directory, release the lease)
    and for the few lines between making a resource and handing it to its owner. The first
    signal that arrives is remembered; the previous handlers come back first and then the
    :class:`SignalExit` of that signal is raised (a block that raised on its own is replaced by
    it: the human's signal wins). Outside the main thread nothing can be installed and the
    block runs unchanged.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    got: list[int] = []

    def remember(signum: int, _frame: FrameType | None) -> None:
        if not got:
            got.append(signum)

    previous = {sig: signal.signal(sig, remember) for sig in _SIGNAL_CODES}
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
        if got:
            raise SignalExit(_SIGNAL_CODES[signal.Signals(got[0])], got[0])


def human_present() -> bool:
    """True exactly when ``/dev/tty`` opens for reading and writing.

    The state of stdin, stdout and stderr is never tested for this (interface: Presence).
    """
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(fd)
    return True


class Tty:
    """An open ``/dev/tty`` (read and write). ``close`` is idempotent."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    @property
    def fd(self) -> int:
        if self._fd is None:
            raise ValueError("the terminal is closed")
        return self._fd

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> Tty:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def write(self, text: str) -> None:
        """Write ``text`` as given (the caller has sanitized anything untrusted)."""
        data = memoryview(text.encode("utf-8", "replace"))
        while data:
            data = data[os.write(self.fd, data) :]


def open_tty() -> Tty:
    """Open ``/dev/tty``; with no terminal this is exit 13 ``needs_human`` before any other work."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        raise CliError("needs_human", "no terminal is available for a human to answer") from None
    return Tty(fd)


def window_size(tty: Tty) -> tuple[int, int]:
    """``(R, C)`` of the terminal (TIOCGWINSZ), 24 and 80 for an unknown or non-positive value.

    Read again before every draw and before an answer is accepted (interface: Review screen).
    """
    try:
        size = os.get_terminal_size(tty.fd)
    except OSError:
        return normalize_size(0, 0)
    return normalize_size(size.lines, size.columns)


@contextmanager
def terminal_session(tty: Tty) -> Iterator[None]:
    """Snapshot termios now; on every exit restore it and write the reset sequence.

    Use it around the prompt, the editor and any child that uses the terminal. The restore
    is ``tcsetattr(TCSAFLUSH)``, which also drops input typed meanwhile. It runs for a
    normal exit, an exception, a :class:`SignalExit` and a child that was killed.
    """
    snapshot = termios.tcgetattr(tty.fd)
    try:
        yield
    finally:
        _restore(tty, snapshot)


def _restore(tty: Tty, snapshot: list[Any]) -> None:
    try:
        tty.write(RESET_SEQUENCE)
    except OSError:
        pass
    try:
        termios.tcsetattr(tty.fd, termios.TCSAFLUSH, snapshot)
    except (OSError, termios.error):
        pass


_TRAILING_WAIT = 0.05
"""Seconds the prompt waits for input typed after the answer line."""


def _left_over(fd: int) -> bool:
    """True when any byte is still waiting after the answer line, a partial line included.

    A partial line sits in the line editor and is invisible in canonical mode, so the
    terminal goes non-canonical (``VMIN`` and ``VTIME`` 0) to show it. Any trouble reads
    as input left over, so the answer declines.
    """
    try:
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ICANON
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        ready, _, _ = select.select([fd], [], [], _TRAILING_WAIT)
        return bool(ready) and bool(os.read(fd, 4096))
    except (OSError, termios.error, ValueError):
        return True


def prompt(tty: Tty, question: str) -> bool:
    """Ask ``question`` and read one answer line; True only for ``y`` or ``yes``.

    This is :func:`read_answer` with the yes-or-no test; see it for every rule.
    """
    return read_answer(tty, question) in ("y", "yes")


def read_answer(tty: Tty, question: str) -> str | None:
    """Ask ``question`` and read one answer line; the trimmed, lower-cased line, or ``None``.

    The review loop's key reader (``e``, ``v``, ``accept``, ``y``, ``yes``, ``q``): it only
    reads the line; the caller compares it with the keys the screen offered (exact words,
    nothing guessed), and ``prompt`` turns it into a yes or no. The terminal is put in canonical
    mode with echo and signal generation, pending input is dropped before the question is shown
    (stale typed-ahead input never answers it) and again after the read. ``None`` (a decline):
    EOF, a partial line, a line over :data:`PROMPT_LINE_CAP` characters, a line that is not
    ASCII, a bracketed paste, any input left after the line (a second line or a partial one,
    looked for during 50 ms) and a terminal that hangs up. Ctrl-C raises :class:`SignalExit`
    (130) after the terminal is restored; the prompt line is always closed with a newline.
    """
    fd = tty.fd
    with terminal_session(tty):
        attrs = termios.tcgetattr(fd)
        attrs[0] |= termios.ICRNL
        attrs[3] |= (
            termios.ICANON | termios.ECHO | termios.ISIG | termios.ECHOE | termios.ECHOCTL
        )  # ECHOCTL: a typed ESC shows as ^[, never raw (issue #86)
        # NOFLSH: a signal character must not make the driver drop its output, or the
        # newline that closes the prompt line could be lost (issue #64).
        attrs[3] |= termios.NOFLSH
        termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)  # also drops pending input
        termios.tcflush(fd, termios.TCIFLUSH)
        try:
            try:
                tty.write(_PASTE_ON + sanitize(question))
            except OSError:
                return None
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
        except KeyboardInterrupt:
            _close_line(tty)
            raise SignalExit(130, signal.SIGINT) from None
        except SignalExit:  # the caller's handlers (raise_on_signals) got there first
            _close_line(tty)
            raise
        try:
            extra = data.endswith(b"\n") and _left_over(fd)
        except KeyboardInterrupt:
            _close_line(tty)
            raise SignalExit(130, signal.SIGINT) from None
        except SignalExit:
            _close_line(tty)
            raise
        termios.tcflush(fd, termios.TCIFLUSH)
        try:
            tty.write(_PASTE_OFF)
            if not data.endswith(b"\n") or extra:  # the echo did not close the line
                tty.write("\n")
        except OSError:
            return None
    if extra or not data.endswith(b"\n") or BRACKETED_PASTE_START in data:
        return None
    line = data[:-1].rstrip(b"\r")
    if len(line) > PROMPT_LINE_CAP:
        return None
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError:
        return None
    return text.strip(" \t").lower()


def _close_line(tty: Tty) -> None:
    try:
        tty.write("\n")
    except OSError:
        pass
