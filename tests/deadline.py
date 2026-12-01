"""A per-test deadline: a hang in a test fails that test instead of costing the whole CI job.

``deadline(seconds, name)`` arms ``SIGALRM`` through ``setitimer`` and raises ``TestDeadline``
when it fires. ``TestDeadline`` is a ``BaseException``, so a blanket ``except Exception`` in the
code under test cannot swallow it, and the ``finally`` blocks of the fixtures still run (the
``pty`` fixture kills its child's process group there).

The deadline is Linux only: where ``SIGALRM`` or ``setitimer`` is missing, or off the main
thread (a signal handler can only be installed there), it does nothing. A test that arms its own
alarm (``tests/test_artifact.py``) saves and restores the handler and the timer, so it nests.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager

# Well above the slowest test (pty tests wait at most DEFAULT_TIMEOUT = 10 s per step),
# and equal to ``faulthandler_timeout`` in pyproject.toml, which dumps every stack at the same moment.
DEFAULT_SECONDS = 60.0


class TestDeadline(BaseException):
    """Raised by the deadline timer; not an ``Exception``, so a blanket handler cannot swallow it."""

    __test__ = False  # pytest would otherwise try to collect it from a test module


def available() -> bool:
    return (
        hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def deadline(seconds: float, name: str) -> Iterator[None]:
    """Raise ``TestDeadline`` in the main thread when the block runs longer than ``seconds``."""
    if not available():
        yield
        return

    def on_alarm(signum: int, frame: object) -> None:
        raise TestDeadline(f"{name} exceeded its {seconds:g} s deadline")

    old_handler = signal.signal(signal.SIGALRM, on_alarm)
    old_remaining, old_interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        if old_remaining:
            signal.setitimer(signal.ITIMER_REAL, old_remaining, old_interval)
