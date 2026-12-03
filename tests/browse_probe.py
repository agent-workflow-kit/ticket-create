"""A scripted program for the ``run_on_terminal`` tests: run as ``python -P browse_probe.py MODE``.

It runs a child on the terminal it was started on through ``browse.run_on_terminal`` and prints
one line per fact a test waits for. Modes: ``raw`` (the child switches the terminal to raw mode
and exits 3), ``hang`` (the child prints its pid and waits; a SIGTERM to the probe must end both)
and ``early`` (a SIGTERM is already pending when the call starts: the child must never start).
"""

from __future__ import annotations

import os
import signal
import sys
import termios

from ticket_create import browse, terminal

RAW_CHILD = "import termios, tty\ntty.setraw(0)\nraise SystemExit(3)\n"
HANG_CHILD = (
    "import os, sys, time\n"
    "sys.stdout.write(f'child-pid={os.getpid()}\\n'); sys.stdout.flush()\n"
    "time.sleep(30)  # bounded: a leaked child ends by itself\n"
)


def say(text: str) -> None:
    os.write(1, (text + "\n").encode())


def main(mode: str) -> int:
    child = RAW_CHILD if mode == "raw" else HANG_CHILD
    early = [int(signal.SIGTERM)] if mode == "early" else None
    argv = [sys.executable, "-c", child]
    env = {"PATH": ""}
    with terminal.open_tty() as tty:
        before = termios.tcgetattr(tty.fd)
        say("probe-ready")
        try:
            with terminal.raise_on_signals():
                code = browse.run_on_terminal(argv, env=env, tty=tty, grace=2.0, pending=early)
        except terminal.SignalExit as sig:
            say(f"signal-exit={sig.code} restored={termios.tcgetattr(tty.fd) == before}")
            return sig.code
        say(f"code={code} restored={termios.tcgetattr(tty.fd) == before}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
