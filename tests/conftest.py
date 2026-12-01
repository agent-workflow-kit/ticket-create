from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from .deadline import DEFAULT_SECONDS, begin_teardown, deadline, end_teardown
from .manage_support import world  # noqa: F401  (the fixture of the list/show/discard/prune tests)
from .pty_session import DEFAULT_TIMEOUT, PtySession, finalize_sessions, launch


@pytest.fixture
def pty(tmp_path: Path) -> Iterator[Callable[..., PtySession]]:
    """``pty(argv, rows=24, cols=80, ...)`` starts a program on a pseudo-terminal.

    Every session started through it is closed at teardown (its process group killed,
    the leader reaped, the master end closed), whether the test passed, failed or timed out.
    A close failure, or output the emulator does not model (unless the test sets
    ``session.expect_unhandled = True``), fails the test at teardown.
    """
    sessions: list[PtySession] = []

    def start(
        argv: list[str],
        *,
        rows: int = 24,
        cols: int = 80,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> PtySession:
        session = launch(
            argv, home=tmp_path / "home", rows=rows, cols=cols, env=env, timeout=timeout
        )
        sessions.append(session)
        return session

    try:
        yield start
    finally:
        finalize_sessions(sessions)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    end_teardown()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Teardown deadlines raise an ``Exception`` and get a fresh timer (``tests/deadline.py``)."""
    begin_teardown()


@pytest.fixture(autouse=True)
def _per_test_deadline(request: pytest.FixtureRequest) -> Iterator[None]:
    """A test (with its fixtures) that runs past 60 s fails with ``TestDeadline``.

    Linux only; see ``tests/deadline.py``. ``faulthandler_timeout`` in pyproject.toml dumps
    every thread's stack at the same moment, so the hang's location is in the log.
    """
    with deadline(DEFAULT_SECONDS, request.node.nodeid):
        yield


@pytest.fixture(autouse=True)
def _isolated_process_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches the user's real programs or configuration.

    PATH is empty, so a test that needs a binary must name it by absolute path
    (the fakes in ``tests/fakebin/`` are passed explicitly). HOME and the XDG
    directories point into the test's own temporary directory.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
