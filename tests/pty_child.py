"""A scripted program for the pseudo-terminal harness tests (issue #17).

Run as ``python -I pty_child.py MODE [ARG]``. Every mode talks only to the terminal it
was started on, and prints a line a test can wait for. It never writes outside it.
"""

from __future__ import annotations

import fcntl
import os
import select
import signal
import struct
import sys
import termios
import tty
from types import FrameType


def out(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def tty_size() -> str:
    """The size ``/dev/tty`` reports; opening it proves the pseudo-terminal is controlling."""
    fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    try:
        rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    finally:
        os.close(fd)
    return f"{rows}x{cols}"


def wait_for_input() -> int:
    """Block until a complete line (or any byte, in raw mode) is waiting; return how many bytes."""
    select.select([0], [], [])
    return struct.unpack("i", fcntl.ioctl(0, termios.FIONREAD, b"\0\0\0\0"))[0]


def on_winch(_signum: int, _frame: FrameType | None) -> None:
    out(f"winch {tty_size()}\n")


def mode_size() -> None:
    signal.signal(signal.SIGWINCH, on_winch)
    out(f"ready {tty_size()}\n")
    for line in sys.stdin:
        if line.strip() == "size":
            out(f"size {tty_size()}\n")
        elif line.strip() == "quit":
            return


def mode_lines() -> None:
    for number in range(1, 31):
        out(f"line {number}\n")
    out("x" * 100 + "\n")
    out("done\n")
    sys.stdin.readline()


def mode_typeahead(flush: bool) -> None:
    out("booted\n")
    pending = wait_for_input()  # input typed before the prompt is already queued
    out(f"pending={pending}\n")
    if flush:
        termios.tcflush(0, termios.TCIFLUSH)
    out("prompt> ")
    line = sys.stdin.readline()
    out(f"got:{line.rstrip()!r}\n")


def mode_raw() -> None:
    tty.setraw(0, termios.TCSANOW)
    out("\x1b[?2004h")
    out("raw-ready\r\n")
    while True:
        data = os.read(0, 4096)
        if not data:
            out("raw-eof\r\n")
            return
        out(f"keys={data!r}\r\n")
        if data == b"q":
            return


def mode_eof() -> None:
    out("type\n")
    while True:
        line = sys.stdin.readline()
        if line == "":
            out("eof\n")
            return
        out(f"line:{line.rstrip()!r}\n")


def mode_sigint() -> None:
    out("running\n")
    try:
        sys.stdin.readline()
    except KeyboardInterrupt:
        out("interrupted\n")
        sys.exit(130)


def mode_signals() -> None:
    def on_usr1(_signum: int, _frame: FrameType | None) -> None:
        out("got SIGUSR1\n")

    def on_term(_signum: int, _frame: FrameType | None) -> None:
        out("got SIGTERM\n")
        sys.exit(0)

    signal.signal(signal.SIGUSR1, on_usr1)
    signal.signal(signal.SIGTERM, on_term)
    out("ready\n")
    while True:
        signal.pause()


def mode_stubborn() -> None:
    """Ignores every polite way of ending it; only SIGKILL works."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_IGN)
    out(f"stubborn pid={os.getpid()}\n")
    while True:
        signal.pause()


def mode_exit() -> None:
    out("bye\n")
    sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)


MODES = {
    "size": mode_size,
    "lines": mode_lines,
    "typeahead": lambda: mode_typeahead(False),
    "typeahead-flush": lambda: mode_typeahead(True),
    "raw": mode_raw,
    "eof": mode_eof,
    "sigint": mode_sigint,
    "signals": mode_signals,
    "stubborn": mode_stubborn,
    "exit": mode_exit,
}

if __name__ == "__main__":
    MODES[sys.argv[1]]()
