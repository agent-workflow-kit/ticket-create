"""The terminal: presence, the one-answer prompt and the terminal restore (issue #30).

Every behavior runs in a child on a real pseudo-terminal (``tests/pty_child.py``,
modes ``tc-*``); the child prints what it saw and the test waits on the screen.
"""

from __future__ import annotations

import errno
import os
import signal
import sys
import termios
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ticket_create import gateway, terminal
from ticket_create.terminal import SignalExit, Tty, prompt

from .pty_session import BACKSPACE, ENTER, PtySession, base_env

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]
PROMPT = "Create? [y/N]"


def child(mode: str, *args: str) -> list[str]:
    return [sys.executable, "-I", CHILD, mode, *args]


def prompt_session(pty: Pty, *flags: str, rows: int = 24, cols: int = 80) -> PtySession:
    s = pty(child("tc-prompt", *flags), rows=rows, cols=cols)
    s.wait_for("Q" * cols if "wide" in flags else PROMPT)
    return s


def answer(s: PtySession, text: str) -> None:
    s.line(text)
    s.wait_for("restored=True")


# --- presence ---------------------------------------------------------------------


def test_open_tty_without_a_terminal_is_exit_13_needs_human(tmp_path: Path) -> None:
    # gateway.run gives the child its own session: no controlling terminal.
    result = gateway.run(child("tc-open"), env=base_env(tmp_path), timeout=20)
    assert result.returncode == 13
    assert result.stdout == "cli-error needs_human 13\n"


def test_open_tty_with_a_terminal_opens_and_closes_twice(pty: Pty) -> None:
    s = pty(child("tc-open"))
    s.wait_for("closed")
    assert s.wait_exit() == 0


# --- the prompt: accepted answers -------------------------------------------------


@pytest.mark.parametrize("typed", ["y", "yes", "Y", "YES", "Yes", "  yes  ", "\ty"])
def test_prompt_accepts_only_y_or_yes(pty: Pty, typed: str) -> None:
    s = prompt_session(pty)
    answer(s, typed)
    assert "accepted=True" in s.screen
    assert "restored=True" in s.screen
    assert s.wait_exit() == 0


def test_prompt_accepts_a_line_of_exactly_64_characters(pty: Pty) -> None:
    s = prompt_session(pty)
    answer(s, "y" + " " * 63)
    assert "accepted=True" in s.screen


def test_prompt_honours_the_erase_key(pty: Pty) -> None:
    s = prompt_session(pty)
    s.send("n" + BACKSPACE + "y" + ENTER)
    s.wait_for("restored=True")
    assert "accepted=True" in s.screen


# --- the prompt: declines ---------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    ["", "n", "no", "yy", "yes please", "yeah", "yes!", "ｙ", "yés", "y;", "1", "true"],
)
def test_prompt_declines_every_other_line(pty: Pty, typed: str) -> None:
    s = prompt_session(pty)
    answer(s, typed)
    assert "accepted=False" in s.screen
    assert s.wait_exit() == 0


def test_prompt_declines_a_line_over_64_characters(pty: Pty) -> None:
    s = prompt_session(pty)
    answer(s, "y" + " " * 64)
    assert "accepted=False" in s.screen


def test_prompt_declines_eof(pty: Pty) -> None:
    s = prompt_session(pty)
    s.eof()
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen


def test_prompt_declines_a_partial_line_ended_by_eof(pty: Pty) -> None:
    s = prompt_session(pty)
    s.send("y")
    s.eof()
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen


def test_prompt_declines_a_bracketed_paste(pty: Pty) -> None:
    s = prompt_session(pty)
    assert s.emulator.bracketed_paste  # the prompt asked the terminal to bracket pastes
    s.paste("y")
    s.send(ENTER)
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen
    assert not s.emulator.bracketed_paste  # and turned the mode off again


def test_prompt_declines_a_paste_that_carries_its_own_newline(pty: Pty) -> None:
    s = prompt_session(pty)
    s.paste("yes\n")
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen


@pytest.mark.parametrize("typed", ["y\nextra\n", "y\nn\n", "y\nfoo", "yes\nx"])
def test_prompt_declines_extra_pending_input_and_drops_it(pty: Pty, typed: str) -> None:
    s = prompt_session(pty)
    s.send(typed)
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen
    assert "pending-after=0" in s.screen


def test_stale_typed_ahead_input_never_answers_the_prompt(pty: Pty) -> None:
    s = pty(child("tc-prompt", "ahead"))
    s.wait_for("booted")
    s.send("y\n")  # typed before the prompt exists
    s.wait_for("pending=2")
    s.wait_for(PROMPT)
    s.line("n")  # a stale y that was not flushed would have been the answer
    s.wait_for("restored=True")
    assert "accepted=False" in s.screen


def test_prompt_forces_canonical_mode_echo_and_signals_and_restores_them(pty: Pty) -> None:
    s = pty(child("tc-prompt", "raw"))  # the terminal arrives with no ICANON, ECHO or ISIG
    s.wait_for(PROMPT)
    s.send("yes")
    s.wait_for("yes")  # echo is on
    s.send(ENTER)
    s.wait_for("restored=True")
    assert "accepted=True" in s.screen
    assert "restored=True" in s.screen  # the raw mode it arrived in is back


def test_a_typed_escape_is_echoed_as_caret_bracket_even_when_the_terminal_had_echoctl_off(
    pty: Pty,
) -> None:
    """The prompt forces ECHOCTL on (issue #86), like the viewer: no raw ESC reaches the screen."""
    s = pty(child("tc-prompt", "noctl"))
    s.wait_for(PROMPT)
    s.send("\x1b[31mX")  # no Enter: the bytes wait in the line editor and are echoed
    s.wait_for("^[[31mX", timeout=5)  # a raw ESC would be eaten by the emulator as a color code
    s.send("\x15" + ENTER)  # kill the line, then an empty answer
    s.wait_for("restored=True")
    assert not s.emulator.unhandled
    assert s.wait_exit() == 0


class HangUpTty(Tty):
    """A terminal whose answer arrives with the question and whose later writes fail (EIO)."""

    def __init__(self, fd: int, master: int, answer: bytes) -> None:
        super().__init__(fd)
        self._master = master
        self._answer = answer
        self.writes = 0

    def write(self, text: str) -> None:
        self.writes += 1
        if self.writes > 1:
            raise OSError(errno.EIO, "hung up")
        super().write(text)
        os.write(self._master, self._answer)  # typed after the question is shown


def test_prompt_declines_when_the_terminal_hangs_up_after_the_answer() -> None:
    master, slave = os.openpty()
    tty = HangUpTty(slave, master, b"y\n")
    try:
        assert prompt(tty, "Create? [y/N] ") is False
    finally:
        tty.close()
        os.close(master)


# --- the prompt: signals ----------------------------------------------------------


def test_ctrl_c_at_the_prompt_exits_130_and_restores_the_terminal(pty: Pty) -> None:
    s = prompt_session(pty, "raw")  # starts raw, so a restore that did not run shows
    s.interrupt()
    s.wait_for("restored=True")
    assert not s.emulator.bracketed_paste  # the reset sequence was written
    assert "signal-exit 130" in s.screen
    assert "restored=True" in s.screen
    assert "accepted=" not in s.screen
    assert s.wait_exit() == 130


class AnsweringTty(Tty):
    """A terminal whose answer arrives with the question; the writes are recorded."""

    def __init__(self, fd: int, master: int, answer: bytes) -> None:
        super().__init__(fd)
        self._master = master
        self._answer = answer
        self.written: list[str] = []

    def write(self, text: str) -> None:
        self.written.append(text)
        super().write(text)
        if len(self.written) == 1:
            os.write(self._master, self._answer)


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SignalExit(130, signal.SIGINT)])
def test_ctrl_c_while_draining_extra_input_closes_the_line_and_exits_130(
    monkeypatch: pytest.MonkeyPatch, raised: BaseException
) -> None:
    def interrupted(fd: int) -> bool:
        raise raised

    monkeypatch.setattr(terminal, "_left_over", interrupted)
    master, slave = os.openpty()
    tty = AnsweringTty(slave, master, b"y\n")
    try:
        with pytest.raises(SignalExit) as caught:
            prompt(tty, "Create? [y/N] ")
        assert caught.value.code == 130
        assert tty.written[1] == "\n"  # the question, then the closing newline
    finally:
        tty.close()
        os.close(master)


class InterruptedWriteTty(Tty):
    """A terminal whose first write (the question) is cut short by a signal."""

    def __init__(self, fd: int, raised: BaseException) -> None:
        super().__init__(fd)
        self._raised = raised
        self.written: list[str] = []

    def write(self, text: str) -> None:
        self.written.append(text)
        if len(self.written) == 1:
            raise self._raised
        super().write(text)


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SignalExit(130, signal.SIGINT)])
def test_ctrl_c_while_the_question_is_written_closes_the_line_and_exits_130(
    raised: BaseException,
) -> None:
    master, slave = os.openpty()
    tty = InterruptedWriteTty(slave, raised)
    try:
        with pytest.raises(SignalExit) as caught:
            prompt(tty, "Create? [y/N] ")
        assert caught.value.code == 130
        assert tty.written[1] == "\n"  # the question was cut short; the line is still closed
    finally:
        tty.close()
        os.close(master)


class InspectingTty(Tty):
    """A terminal that records the local flags in force when the question is shown."""

    def __init__(self, fd: int, master: int) -> None:
        super().__init__(fd)
        self._master = master
        self.lflag_at_question: int | None = None

    def write(self, text: str) -> None:
        super().write(text)
        if self.lflag_at_question is None:
            self.lflag_at_question = termios.tcgetattr(self.fd)[3]
            os.write(self._master, b"y\n")


def test_the_prompt_sets_noflsh_while_asking_and_restores_the_flags() -> None:
    # NOFLSH: the kernel must not drop the driver's output (the closing newline) when a
    # signal character arrives.
    master, slave = os.openpty()
    before = termios.tcgetattr(slave)
    before[3] &= ~termios.NOFLSH
    termios.tcsetattr(slave, termios.TCSANOW, before)
    tty = InspectingTty(slave, master)
    try:
        assert prompt(tty, "Create? [y/N] ") is True
        assert tty.lflag_at_question is not None
        assert tty.lflag_at_question & termios.NOFLSH
        assert termios.tcgetattr(slave)[3] == before[3]  # terminal_session put it back
    finally:
        tty.close()
        os.close(master)


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)]
)
def test_a_signal_at_the_prompt_exits_with_its_code_and_restores(
    pty: Pty, sig: signal.Signals, code: int
) -> None:
    s = prompt_session(pty, "raw")  # starts raw, so a restore that did not run shows
    s.send_signal(sig)
    s.wait_for("restored=True")
    assert not s.emulator.bracketed_paste  # the reset sequence was written
    assert f"signal-exit {code}" in s.screen
    assert "restored=True" in s.screen
    assert s.wait_exit() == code


@pytest.mark.parametrize(("rows", "cols"), [(24, 80), (10, 40)])
@pytest.mark.parametrize(
    ("outcome", "echo", "result"),
    [
        ("y", "y", "accepted=True"),
        ("n", "n", "accepted=False"),
        ("eof", "", "accepted=False"),
        ("ctrl-c", "^C", "signal-exit 130"),
    ],
)
def test_the_prompt_line_is_closed_whatever_the_answer(
    pty: Pty, outcome: str, echo: str, result: str, rows: int, cols: int
) -> None:
    s = prompt_session(pty, rows=rows, cols=cols)
    if outcome == "eof":
        s.eof()
    elif outcome == "ctrl-c":
        s.interrupt()
    else:
        s.line(outcome)
    s.wait_for("restored=True")
    lines = [line for line in s.lines if line]  # the screen is padded with empty rows
    assert lines[0] == "booted"
    assert lines[1] == f"{PROMPT} {echo}".rstrip()  # the answer stays on the question's row
    assert lines[2] == result  # the child's report starts on a row of its own
    assert lines[-1] == "restored=True"


@pytest.mark.parametrize(("rows", "cols"), [(24, 80), (10, 40)])
def test_a_question_as_wide_as_the_terminal_still_closes_its_line(
    pty: Pty, rows: int, cols: int
) -> None:
    s = prompt_session(pty, "wide", rows=rows, cols=cols)
    s.line("y")
    s.wait_for("restored=True")
    assert s.lines[:3] == ["booted", "Q" * cols, "y"]  # the echo wraps; nothing is lost
    assert s.lines[3] == "accepted=True"


# --- the terminal session ---------------------------------------------------------


@pytest.mark.parametrize(("how", "code"), [("normal", 0), ("raise", 0), ("signal", 143)])
def test_terminal_session_restores_termios_and_the_modes_on_every_exit(
    pty: Pty, how: str, code: int
) -> None:
    s = pty(child("tc-session", how))
    s.wait_for("restored=True")
    assert "restored=True" in s.screen
    e = s.emulator
    assert not e.bracketed_paste
    assert not e.alternate_screen
    assert e.mouse_modes == set()
    assert e.cursor_visible
    assert e.autowrap
    assert s.wait_exit() == code


# --- deferred signals -------------------------------------------------------------------------


def test_deferred_signals_hold_a_signal_until_the_block_ends_then_raise_signal_exit() -> None:
    from ticket_create.terminal import deferred_signals

    seen: list[str] = []

    def boom(signum: int, frame: object) -> None:  # what a signal does outside the block
        raise AssertionError("the previous handler ran inside the block")

    old = signal.signal(signal.SIGTERM, boom)
    try:
        with pytest.raises(SignalExit) as caught:
            with deferred_signals():
                signal.raise_signal(signal.SIGTERM)
                signal.raise_signal(signal.SIGINT)  # only the first is remembered
                seen.append("the block ran to its end")
        assert signal.getsignal(signal.SIGTERM) is boom  # restored before the raise
    finally:
        signal.signal(signal.SIGTERM, old)
    assert seen == ["the block ran to its end"]
    assert (caught.value.code, caught.value.signum) == (143, signal.SIGTERM)


def test_deferred_signals_without_a_signal_change_nothing() -> None:
    from ticket_create.terminal import deferred_signals

    before = signal.getsignal(signal.SIGINT)
    with deferred_signals():
        pass
    assert signal.getsignal(signal.SIGINT) is before


class _Unhandled(BaseException):
    """What a signal raises where no handler of the code under test is installed."""


@pytest.fixture
def guarded_signals() -> Iterator[Callable[[int], object]]:
    """SIGINT, SIGHUP and SIGTERM raise ``_Unhandled`` instead of ending the test run.

    Yields ``getsignal``-like access to the guard handler of a signal.
    """

    def boom(signum: int, frame: object) -> None:
        raise _Unhandled

    old = {sig: signal.signal(sig, boom) for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    try:
        yield lambda signum: boom
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def test_deferred_signals_replace_an_exception_of_the_block_with_the_signal_exit(
    guarded_signals: Callable[[int], object],
) -> None:
    from ticket_create.terminal import deferred_signals

    with pytest.raises(SignalExit) as caught:
        with deferred_signals():
            signal.raise_signal(signal.SIGTERM)
            raise ValueError("the block failed on its own")
    assert (caught.value.code, caught.value.signum) == (143, signal.SIGTERM)
    assert isinstance(caught.value.__context__, ValueError)  # chained, not lost
    assert signal.getsignal(signal.SIGTERM) is guarded_signals(signal.SIGTERM)


def test_an_exception_of_the_block_passes_when_no_signal_came(
    guarded_signals: Callable[[int], object],
) -> None:
    from ticket_create.terminal import deferred_signals

    with pytest.raises(ValueError):
        with deferred_signals():
            raise ValueError("the block failed on its own")
    assert signal.getsignal(signal.SIGTERM) is guarded_signals(signal.SIGTERM)


def test_deferred_signals_inside_raise_on_signals_raise_one_signal_exit_and_restore_it(
    guarded_signals: Callable[[int], object],
) -> None:
    from ticket_create.terminal import deferred_signals, raise_on_signals

    ran: list[str] = []
    with raise_on_signals():
        outer = signal.getsignal(signal.SIGTERM)
        assert outer is not guarded_signals(signal.SIGTERM)
        with pytest.raises(SignalExit) as caught:
            with deferred_signals():
                signal.raise_signal(signal.SIGTERM)  # held: the outer handler must not run
                ran.append("the block ran to its end")
        assert signal.getsignal(signal.SIGTERM) is outer  # the outer handler is back
    assert ran == ["the block ran to its end"]
    assert (caught.value.code, caught.value.signum) == (143, signal.SIGTERM)
    assert signal.getsignal(signal.SIGTERM) is guarded_signals(signal.SIGTERM)


def test_deferred_signals_outside_the_main_thread_pass_through() -> None:
    import threading

    from ticket_create.terminal import deferred_signals

    main_before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    seen: dict[str, object] = {}

    def run() -> None:
        try:
            with deferred_signals():
                seen["inside"] = {sig: signal.getsignal(sig) for sig in main_before}
                seen["ran"] = True
        except BaseException as exc:  # reported to the test, which fails on it
            seen["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    assert seen == {"inside": main_before, "ran": True}  # no handler was installed
