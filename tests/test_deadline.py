"""The per-test deadline: it fires, it cannot be swallowed, it cleans up and it nests."""

from __future__ import annotations

import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from . import deadline as deadline_module
from .deadline import (
    DEFAULT_SECONDS,
    TeardownDeadline,
    TestDeadline,
    available,
    begin_teardown,
    deadline,
    end_teardown,
)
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
    with deadline(30, "pty-outer"):
        with launch(
            [sys.executable, "-I", CHILD, "stubborn"],
            home=tmp_path,
            timeout=30,
        ) as s:
            s.wait_for("stubborn pid=")
            pids.append(s.pid)
            with pytest.raises(TestDeadline):
                with deadline(0.5, "pty"):
                    s.wait_for("never printed")
    assert pids
    assert wait_dead(pids[0])


@needs_alarm
def test_the_fixture_deadline_carries_the_test_id(request: pytest.FixtureRequest) -> None:
    handler = signal.getsignal(signal.SIGALRM)
    assert callable(handler)
    with pytest.raises(TestDeadline) as info:
        handler(signal.SIGALRM, None)
    assert request.node.nodeid in str(info.value)


@needs_alarm
def test_without_an_outer_timer_the_timer_is_cleared_afterwards() -> None:
    saved_remaining, saved_interval = signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        with deadline(5, "t"):
            assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    finally:
        signal.setitimer(signal.ITIMER_REAL, saved_remaining, saved_interval)


@needs_alarm
def test_an_outer_timer_keeps_its_interval_and_loses_the_elapsed_time() -> None:
    saved = signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        signal.setitimer(signal.ITIMER_REAL, 100, 7)
        with deadline(5, "t"):
            time.sleep(0.3)
        remaining, interval = signal.getitimer(signal.ITIMER_REAL)
        assert interval == 7
        assert 99.0 < remaining <= 99.7 + 0.05
    finally:
        signal.setitimer(signal.ITIMER_REAL, *saved)


@needs_alarm
def test_an_outer_timer_that_expired_during_the_block_fires_promptly() -> None:
    saved = signal.setitimer(signal.ITIMER_REAL, 0)
    outer_fired: list[bool] = []

    def outer(signum: int, frame: object) -> None:
        outer_fired.append(True)

    old_handler = signal.signal(signal.SIGALRM, outer)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        with deadline(5, "t"):
            time.sleep(0.3)
        deadline_at = time.monotonic() + 5
        while not outer_fired and time.monotonic() < deadline_at:
            time.sleep(0.01)
        assert outer_fired
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        signal.setitimer(signal.ITIMER_REAL, *saved)


@needs_alarm
def test_a_non_python_handler_is_restored_as_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_signal = signal.signal
    original = signal.getsignal(signal.SIGALRM)

    def signal_returning_none(signum: int, handler: object) -> object:
        real_signal(signum, handler)  # type: ignore[arg-type]
        return None

    monkeypatch.setattr(signal, "signal", signal_returning_none)
    try:
        with deadline(5, "t"):
            pass
        assert signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
    finally:
        real_signal(signal.SIGALRM, original)


def test_without_sigalrm_the_deadline_does_nothing() -> None:
    ran: list[str] = []
    # a private context, so SIGALRM is back before the autouse deadline fixture tears down
    with pytest.MonkeyPatch.context() as patch:
        patch.delattr(signal, "SIGALRM")
        assert not available()
        with deadline(0.01, "t"):
            time.sleep(0.05)
            ran.append("done")
    assert ran == ["done"]


@needs_alarm
def test_in_teardown_the_deadline_is_an_exception_pytest_can_record() -> None:
    """A BaseException from a fixture teardown would escape pytest and skip the later finalizers."""
    finalizers_run: list[str] = []
    begin_teardown()
    try:
        with deadline(0.1, "teardown"):
            try:
                time.sleep(5)
            except Exception as exc:  # what SetupState.teardown_exact does
                assert isinstance(exc, TeardownDeadline)
                finalizers_run.append("recorded")
            finalizers_run.append("later finalizer")
    finally:
        end_teardown()
    assert finalizers_run == ["recorded", "later finalizer"]
    assert signal.getsignal(signal.SIGALRM) is not None


@needs_alarm
def test_a_teardown_gets_a_fresh_timer_after_the_body_one_fired() -> None:
    saved = signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
        begin_teardown()
        try:
            assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= DEFAULT_SECONDS
        finally:
            end_teardown()
    finally:
        signal.setitimer(signal.ITIMER_REAL, *saved)


@needs_alarm
def test_a_teardown_without_an_open_deadline_arms_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skipped test never runs the autouse fixture, so nothing would clear a timer armed here."""
    saved = signal.setitimer(signal.ITIMER_REAL, 0)
    original = signal.getsignal(signal.SIGALRM)
    sentinel = signal.SIG_DFL
    monkeypatch.setattr(deadline_module, "_active", 0)
    signal.signal(signal.SIGALRM, sentinel)
    try:
        begin_teardown()
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) == sentinel
        assert not deadline_module._in_teardown
    finally:
        end_teardown()
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, original)
        signal.setitimer(signal.ITIMER_REAL, *saved)


@needs_alarm
def test_the_body_deadline_is_a_base_exception_again_after_teardown() -> None:
    begin_teardown()
    end_teardown()
    with pytest.raises(TestDeadline):
        with deadline(0.1, "t"):
            time.sleep(5)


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
