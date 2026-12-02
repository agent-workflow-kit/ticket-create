"""The one-line key reader of the review loop (issue #35): ``terminal.read_answer``.

It follows the prompt's rules (the prompt is a thin wrapper over it, and its own tests cover the
declines): the answer is the typed line, trimmed and lower-cased, or ``None`` when the prompt would
decline (EOF, paste, over-long, extra pending input, non-ASCII). The loop then compares the
answer with the keys the screen offered, exactly.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from .pty_session import ENTER, PtySession

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]
QUESTION = "Which key?"


def session(pty: Pty) -> PtySession:
    s = pty([sys.executable, "-I", CHILD, "tc-answer"])
    s.wait_for(QUESTION)
    return s


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("e", "'e'"),
        ("v", "'v'"),
        ("accept", "'accept'"),
        ("y", "'y'"),
        ("yes", "'yes'"),
        ("q", "'q'"),
        ("  E  ", "'e'"),
        ("ACCEPT", "'accept'"),
        ("edit", "'edit'"),  # not a key: the loop compares exactly, the reader does not guess
        ("", "''"),
    ],
)
def test_the_typed_line_comes_back_trimmed_and_lower_case(
    pty: Pty, typed: str, expected: str
) -> None:
    s = session(pty)
    s.line(typed)
    s.wait_for("restored=True")
    assert f"answer={expected}" in s.screen
    assert "restored=True" in s.screen


@pytest.mark.parametrize("typed", ["e\nextra\n", "v\ny\n", "é", "x" * 65])
def test_a_line_the_prompt_would_decline_is_none(pty: Pty, typed: str) -> None:
    s = session(pty)
    s.send(typed + ("" if typed.endswith("\n") else ENTER))
    s.wait_for("restored=True")
    assert "answer=None" in s.screen


def test_eof_and_a_paste_are_none(pty: Pty) -> None:
    s = session(pty)
    s.eof()
    s.wait_for("restored=True")
    assert "answer=None" in s.screen
    p = session(pty)
    p.paste("e")
    p.send(ENTER)
    p.wait_for("restored=True")
    assert "answer=None" in p.screen


def test_ctrl_c_exits_130_after_restoring_the_terminal(pty: Pty) -> None:
    s = session(pty)
    s.interrupt()
    s.wait_for("restored=True")
    assert "signal-exit 130" in s.screen
    assert "restored=True" in s.screen
    assert s.wait_exit() == 130
