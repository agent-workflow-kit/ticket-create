"""The per-test deadline: it fires, it cannot be swallowed, it cleans up and it nests."""

from __future__ import annotations

import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from .deadline import DEFAULT_SECONDS, TestDeadline, available, deadline
from .pty_session import launch

CHILD = str(Path(__file__).parent / "pty_child.py")

needs_alarm = pytest.mark.skipif(not available(), reason="needs SIGALRM on the main thread")


def alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def wait_dead(pid: int, limit: float = 2.0) -> bool:
    end = time.monotonic() + limit
    while alive(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.01)
    return True


@needs_alarm
def test_every_test_runs_under_the_default_deadline() -> None:
    remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    assert 0 < remaining <= DEFAULT_SECONDS


@needs_alarm
def test_a_block_past_its_deadline_raises_and_the_run_continues() -> None:
    with pytest.raises(TestDeadline, match=r"some::test exceeded its 0\.2 s deadline"):
        with deadline(0.2, "some::test"):
            time.sleep(5)
    # the next code in the same process runs normally
    assert sum(range(4)) == 6


@needs_alarm
def test_the_deadline_is_not_an_exception() -> None:
    assert not issubclass(TestDeadline, Exception)
    swallowed = False
    with pytest.raises(TestDeadline):
        with deadline(0.1, "t"):
            try:
                time.sleep(5)
            except Exception:
                swallowed = True
    assert not swallowed


@needs_alarm
def test_a_block_within_its_deadline_clears_the_timer_and_restores_the_handler() -> None:
    before = signal.getsignal(signal.SIGALRM)
    outer = signal.getitimer(signal.ITIMER_REAL)[0]
    with deadline(5, "t"):
        assert signal.getsignal(signal.SIGALRM) is not before
    assert signal.getsignal(signal.SIGALRM) is before
    # the outer (per-test) deadline is running again, not cancelled
    assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= outer


@needs_alarm
def test_a_firing_deadline_restores_the_handler_too() -> None:
    before = signal.getsignal(signal.SIGALRM)
    with pytest.raises(TestDeadline):
        with deadline(0.1, "t"):
            time.sleep(5)
    assert signal.getsignal(signal.SIGALRM) is before


@needs_alarm
def test_a_deadline_firing_in_a_pty_wait_kills_the_child_group(tmp_path: Path) -> None:
    pids: list[int] = []
    with pytest.raises(TestDeadline):
        with deadline(0.5, "pty"):
            with launch(
                [sys.executable, "-I", CHILD, "stubborn"],
                home=tmp_path,
                timeout=30,
            ) as s:
                s.wait_for("stubborn pid=")
                pids.append(s.pid)
                s.wait_for("never printed")
    assert pids
    assert wait_dead(pids[0])


def test_off_the_main_thread_the_deadline_does_nothing() -> None:
    result: list[str] = []

    def body() -> None:
        with deadline(0.05, "thread"):
            time.sleep(0.2)
            result.append("finished")

    thread = threading.Thread(target=body)
    thread.start()
    thread.join(5)
    assert result == ["finished"]
