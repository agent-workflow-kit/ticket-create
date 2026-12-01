"""A per-test deadline: a hang in a test fails that test instead of costing the whole CI job.

``deadline(seconds, name)`` arms ``SIGALRM`` through ``setitimer`` and raises ``TestDeadline``
when it fires. ``TestDeadline`` is a ``BaseException``, so a blanket ``except Exception`` in the
code under test cannot swallow it, and the ``finally`` blocks of the fixtures still run (the
``pty`` fixture kills its child's process group there).

During a fixture teardown the deadline raises ``TeardownDeadline`` instead, an ``Exception``:
pytest's ``SetupState.teardown_exact`` catches only ``Exception`` (and ``OutcomeException``), so
a ``BaseException`` from one finalizer would skip every later finalizer, including the autouse
deadline fixture's own ``finally``, and leave the following tests without a deadline. The
conftest hooks call ``begin_teardown`` / ``end_teardown`` around the teardown phase;
``begin_teardown`` also arms a fresh one-shot timer, because the timer is spent when it fired
in the test body. It does both only while a ``deadline`` block is open: a skipped test never
runs the autouse fixture, so nothing would clear that timer.

What bounds a hang after the deadline already fired: a teardown gets its own fresh
``DEFAULT_SECONDS`` timer (above), so a hang in one teardown fails that test with an error and
the run goes on. ``faulthandler_timeout`` only dumps the stacks (it does not kill), and nothing
bounds a second hang inside the code that handles the ``TeardownDeadline`` itself.

The deadline is Linux only: where ``SIGALRM`` or ``setitimer`` is missing, or off the main
thread (a signal handler can only be installed there), it does nothing. A block that arms its own
timer nests: ``deadline`` saves the handler and the timer on entry and restores them on exit,
less the time the block took.
"""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

# Well above the slowest test (pty tests wait at most DEFAULT_TIMEOUT = 10 s per step),
# and equal to ``faulthandler_timeout`` in pyproject.toml (which dumps every stack then).
DEFAULT_SECONDS = 60.0

_in_teardown = False
_active = 0  # how many deadline blocks (with an installed handler) are open


class TestDeadline(BaseException):
    """Raised by the deadline timer; not an ``Exception``, so ``except Exception`` misses it."""

    __test__ = False  # pytest would otherwise try to collect it from a test module


class TeardownDeadline(Exception):
    """The deadline firing during a fixture teardown; an ``Exception`` so pytest records it."""


def available() -> bool:
    return (
        hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )


def begin_teardown() -> None:
    """Switch the deadline to ``TeardownDeadline`` and arm a fresh timer for the teardown."""
    global _in_teardown
    if not _active:
        # No deadline block is open (the test was skipped, or its setup failed before the autouse
        # fixture ran): nothing would ever clear a timer armed now, and SIGALRM may be SIG_DFL.
        return
    _in_teardown = True
    if available():
        signal.setitimer(signal.ITIMER_REAL, DEFAULT_SECONDS)


def end_teardown() -> None:
    global _in_teardown
    _in_teardown = False


@contextmanager
def deadline(seconds: float, name: str) -> Iterator[None]:
    """Raise ``TestDeadline`` in the main thread when the block runs longer than ``seconds``."""
    if not available():
        yield
        return

    def on_alarm(signum: int, frame: object) -> None:
        message = f"{name} exceeded its {seconds:g} s deadline"
        if _in_teardown:
            raise TeardownDeadline(message)
        raise TestDeadline(message)

    global _active
    entered = time.monotonic()
    old_handler = signal.signal(signal.SIGALRM, on_alarm)
    old_remaining, old_interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    _active += 1
    try:
        yield
    finally:
        _active -= 1
        signal.setitimer(signal.ITIMER_REAL, 0)
        # signal.signal returns None for a handler not installed from Python
        signal.signal(signal.SIGALRM, signal.SIG_DFL if old_handler is None else old_handler)
        if old_remaining:
            left = max(old_remaining - (time.monotonic() - entered), 1e-6)
            signal.setitimer(signal.ITIMER_REAL, left, old_interval)
