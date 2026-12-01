"""``discard`` confirmation through the real terminal prompt (issue #30 swap).

The command runs in a child on a real pseudo-terminal (``tests/pty_child.py``, mode
``discard``); only agent-spawn is replaced. ``prune`` asks nothing, so it has no prompt.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from ticket_create import gateway

from .manage_support import World
from .pty_session import PtySession, base_env

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]
QUESTION = "Discard 1 draft(s)? [y/N]"


def start(pty: Pty, world: World) -> tuple[PtySession, str]:
    draft = world.draft(1, "ready")
    s = pty([sys.executable, "-I", CHILD, "discard", draft])
    s.wait_for(QUESTION)
    return s, draft


def test_yes_discards_the_draft(pty: Pty, world: World) -> None:
    s, _ = start(pty, world)
    s.line("yes")
    s.wait_for("exit=")
    assert s.wait_exit() == 0
    assert world.ids() == []


def test_no_declines_with_exit_20_and_keeps_the_draft(pty: Pty, world: World) -> None:
    s, draft = start(pty, world)
    s.line("n")
    s.wait_for("exit=20")
    assert s.wait_exit() == 20
    assert world.ids() == [draft]


def test_eof_declines(pty: Pty, world: World) -> None:
    s, draft = start(pty, world)
    s.eof()
    s.wait_for("exit=20")
    assert s.wait_exit() == 20
    assert world.ids() == [draft]


def test_a_paste_declines(pty: Pty, world: World) -> None:
    s, draft = start(pty, world)
    s.paste("y")
    s.send("\r")
    s.wait_for("exit=20")
    assert s.wait_exit() == 20
    assert world.ids() == [draft]


def test_extra_input_after_the_answer_declines(pty: Pty, world: World) -> None:
    s, draft = start(pty, world)
    s.send("y\nextra\n")
    s.wait_for("exit=20")
    assert s.wait_exit() == 20
    assert world.ids() == [draft]


def test_stale_typed_ahead_input_is_not_the_answer(pty: Pty, world: World) -> None:
    draft = world.draft(1, "ready")
    s = pty([sys.executable, "-I", CHILD, "discard", draft])
    s.send("y\n")  # typed before the question exists; the prompt drops it
    s.wait_for(QUESTION)
    s.line("n")
    s.wait_for("exit=20")
    assert world.ids() == [draft]


def test_ctrl_c_exits_130_and_keeps_the_draft(pty: Pty, world: World) -> None:
    s, draft = start(pty, world)
    s.interrupt()
    assert s.wait_exit() == 130
    assert world.ids() == [draft]


def test_the_terminal_is_restored_after_the_answer(pty: Pty, world: World) -> None:
    s, _ = start(pty, world)
    s.line("y")
    s.wait_for("exit=0")
    assert not s.emulator.bracketed_paste


def test_without_a_terminal_it_exits_13(tmp_path: Path, world: World) -> None:
    draft = world.draft(1, "ready")
    result = gateway.run(
        [sys.executable, "-I", CHILD, "discard", draft], env=base_env(tmp_path / "home"), timeout=30
    )
    assert result.returncode == 13
    assert world.ids() == [draft]
