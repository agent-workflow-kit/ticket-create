"""The real ``ticket-create browse`` on a pseudo-terminal (design D-41).

Needs the ``tui`` extra. These tests start the command exactly as a user would, with an explicit
environment (private HOME and XDG directories, an empty PATH), and check what only a real terminal
shows: the screen comes up and goes away, the exit codes of ``q`` and of the signals, the terminal
modes after every exit, the intent file, and that ``discard`` runs on the human's own terminal and
asks its own question while the picker waits.
"""

from __future__ import annotations

import json
import signal
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

pytest.importorskip("textual")

from tests import golden  # noqa: E402
from tests.manage_support import World, did  # noqa: E402
from tests.pty_session import PtySession  # noqa: E402

Start = Callable[..., PtySession]


def argv(*extra: str) -> list[str]:
    return [sys.executable, "-P", "-m", "ticket_create", "browse", *extra]


def start(pty: Start, *extra: str, rows: int = 30, cols: int = 110) -> PtySession:
    session = pty(argv(*extra), rows=rows, cols=cols)
    session.expect_unhandled = True  # Textual draws with sequences the emulator does not model
    return session


def test_it_draws_the_list_and_q_quits_with_exit_0(world: World, pty: Start) -> None:
    world.draft(1, "ready", title="first title")
    world.draft(2, "failed", title="second title")
    session = start(pty)
    session.wait_for("first title")
    session.wait_for("second title")
    assert session.emulator.alternate_screen and session.emulator.mouse_modes  # it is drawn
    session.send("q")
    assert session.wait_exit() == 0
    assert restored(session)


def test_the_screen_sets_no_background_colour_so_the_terminal_theme_shows(
    world: World, pty: Start
) -> None:
    world.draft(1, "ready", title="first title")
    session = start(pty)
    session.wait_for("first title")
    session.send("q")
    assert session.wait_exit() == 0
    raw = bytes(session.raw)
    assert b"first title" in raw
    assert b"48;5;" not in raw and b"48;2;" not in raw


def restored(session: PtySession) -> bool:
    """The terminal modes the picker and Textual turn on are off again after the exit."""
    e = session.emulator
    return (
        not e.alternate_screen
        and e.cursor_visible
        and not e.mouse_modes
        and not e.bracketed_paste
        and e.autowrap
    )


def test_with_a_result_file_c_records_the_focused_draft_and_runs_nothing(
    world: World, pty: Start, tmp_path: Path
) -> None:
    world.draft(1, "ready", title="first title")
    world.draft(2, "failed", title="second title")
    out = tmp_path / "intent.json"
    session = start(pty, "--focus", did(2)[:8], "--result-file", str(out))
    session.wait_for("second title")
    session.send("c")
    assert session.wait_exit() == 0
    doc = json.loads(out.read_text())
    assert doc == {"intent": "create", "selected": [did(2)]}
    golden.validator("cli/browse.json").validate(doc)
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert restored(session)


def test_q_with_a_result_file_writes_back_and_without_one_writes_nothing(
    world: World, pty: Start, tmp_path: Path
) -> None:
    world.draft(1, "ready", title="first title")
    out = tmp_path / "intent.json"
    with_file = start(pty, "--result-file", str(out))
    with_file.wait_for("first title")
    with_file.send("q")
    assert with_file.wait_exit() == 0
    assert json.loads(out.read_text()) == {"intent": "back", "selected": []}
    out.unlink()
    before = sorted(p.name for p in tmp_path.iterdir())
    plain = start(pty)
    plain.wait_for("first title")
    plain.send("q")
    assert plain.wait_exit() == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    ("how", "code"),
    [
        (signal.SIGTERM, 143),
        (signal.SIGHUP, 129),
        (signal.SIGINT, 130),
        ("ctrl-c", 130),
    ],
)
def test_a_signal_or_ctrl_c_restores_the_terminal_and_writes_nothing(
    world: World, pty: Start, tmp_path: Path, how: object, code: int
) -> None:
    world.draft(1, "ready", title="first title")
    out = tmp_path / "intent.json"
    session = start(pty, "--result-file", str(out))
    session.wait_for("first title")
    if how == "ctrl-c":
        session.interrupt()
    else:
        assert isinstance(how, signal.Signals)
        session.send_signal(how)
    assert session.wait_exit() == code
    assert not out.exists()
    assert restored(session)


def test_discard_runs_on_the_human_terminal_and_asks_its_own_question(
    world: World, pty: Start
) -> None:
    d = world.draft(1, "ready", title="first title")
    session = start(pty)
    session.wait_for("first title")
    session.send("x")
    session.wait_for("Discard 1 draft(s)? [y/N]")
    session.send("n\r")
    session.wait_for("discard exited 20")  # refused: declined; the picker is back
    assert world.ids() == [d]
    session.send("q")
    assert session.wait_exit() == 0
    assert restored(session)


def test_sigterm_while_a_command_owns_the_terminal_ends_both(world: World, pty: Start) -> None:
    d = world.draft(1, "ready", title="first title")
    session = start(pty)
    session.wait_for("first title")
    session.send("x")
    session.wait_for("Discard 1 draft(s)? [y/N]")
    session.send_signal(signal.SIGTERM)
    assert session.wait_exit() == 143
    assert world.ids() == [d]
    assert restored(session)


def test_without_textual_it_exits_2_before_anything_is_written(pty: Start, tmp_path: Path) -> None:
    blocker = tmp_path / "blocker" / "textual"
    blocker.mkdir(parents=True)
    (blocker / "__init__.py").write_text("raise ImportError('blocked for the test')\n")
    out = tmp_path / "intent.json"
    session = pty(
        argv("--result-file", str(out)),
        rows=30,
        cols=110,
        env={"PYTHONPATH": str(blocker.parent)},
    )
    session.wait_for("browse needs the tui extra")
    assert session.wait_exit() == 2
    assert not out.exists()
    assert not (tmp_path / "home" / ".local" / "state").exists()


# --- run_on_terminal, without Textual ------------------------------------------------------

PROBE = str(Path(__file__).with_name("browse_probe.py"))


def probe(pty: Start, mode: str) -> PtySession:
    return pty([sys.executable, "-P", PROBE, mode], rows=24, cols=80)


def test_a_command_that_leaves_the_terminal_raw_is_undone(pty: Start) -> None:
    session = probe(pty, "raw")
    session.wait_for("code=3 restored=True")
    assert session.wait_exit() == 0


def test_sigterm_is_forwarded_to_the_command_and_the_terminal_comes_back(pty: Start) -> None:
    import re

    session = probe(pty, "hang")
    session.wait_for_line(r"child-pid=\d+")
    match = re.search(r"child-pid=(\d+)", session.screen)
    assert match is not None
    child = Path("/proc") / match.group(1)
    assert child.exists()
    session.send_signal(signal.SIGTERM)
    session.wait_for("signal-exit=143 restored=True")
    assert session.wait_exit() == 143
    assert not child.exists()  # the command did not outlive the picker's SIGTERM exit


def test_a_signal_that_arrived_before_the_command_starts_ends_the_call_without_starting_it(
    pty: Start,
) -> None:
    session = probe(pty, "early")
    session.wait_for("signal-exit=143 restored=True")
    assert session.wait_exit() == 143
    assert "child-pid" not in session.screen
