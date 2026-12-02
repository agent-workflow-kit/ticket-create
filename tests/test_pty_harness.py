"""The pseudo-terminal harness drives a real program on a real pseudo-terminal (issue #17)."""

from __future__ import annotations

import errno
import os
import re
import resource
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ticket_create.gateway import PtyCloseError, PtyStartError, spawn_pty

from .pty_session import (
    CTRL_C,
    PtySession,
    ScreenTimeout,
    base_env,
    finalize_sessions,
    launch,
)
from .terminal import Emulator

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]


def child(mode: str, *args: str) -> list[str]:
    return [sys.executable, "-I", CHILD, mode, *args]


def alive(pid: int) -> bool:
    """True while ``pid`` exists and is not a zombie (reads /proc, never signals)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def wait_dead(pid: int, limit: float = 2.0) -> bool:
    """True once ``pid`` is gone, polled against a bounded monotonic deadline (a kill is async)."""
    deadline = time.monotonic() + limit
    while alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


needs_proc = pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")


def done_and_newline(e: Emulator) -> bool:
    """The "done" line is complete and the cursor is on the row below it.

    Waiting for the text "done" alone can return between the word and the newline that follows
    (a pty read may end there), so the screen has not scrolled yet and the lines are one off.
    """
    lines = e.lines()
    return len(lines) >= 2 and lines[-2] == "done" and lines[-1] == ""


# the screen ---------------------------------------------------------------------------


def test_the_screen_after_a_scripted_run_at_24_by_80(pty: Pty) -> None:
    s = pty(child("lines"), rows=24, cols=80)
    s.wait_for(done_and_newline)
    assert s.lines[-1] == ""  # the cursor row
    assert s.lines[-2] == "done"
    assert s.lines[-3] == "x" * 20  # 100 characters wrapped at 80 columns
    assert s.lines[-4] == "x" * 80
    assert s.lines[-5] == "line 30"
    assert s.lines[0] == "line 11"
    assert s.emulator.cursor == (23, 0)
    assert len(s.lines) == 24


def test_the_screen_after_a_scripted_run_at_10_by_40(pty: Pty) -> None:
    s = pty(child("lines"), rows=10, cols=40)
    s.wait_for(done_and_newline)
    assert s.lines == [
        *(f"line {n}" for n in range(26, 31)),
        "x" * 40,
        "x" * 40,
        "x" * 20,
        "done",
        "",
    ]
    assert s.emulator.scrollback[0] == "line 1"


def test_the_child_sees_the_pseudo_terminal_as_its_controlling_terminal(pty: Pty) -> None:
    s = pty(child("size"), rows=17, cols=53)
    s.wait_for("ready 17x53")


# resize --------------------------------------------------------------------------------


def test_a_resize_reaches_the_process_and_the_next_read_sees_the_new_size(pty: Pty) -> None:
    s = pty(child("size"), rows=24, cols=80)
    s.wait_for("ready 24x80")
    s.resize(10, 40)
    s.wait_for("winch 10x40")
    s.line("size")
    s.wait_for("size 10x40")
    assert (s.emulator.rows, s.emulator.cols) == (10, 40)
    s.resize(30, 120)
    s.wait_for("winch 30x120")


@pytest.mark.parametrize("rows, cols", [(0, 80), (24, 0), (70000, 80), (-1, 5)])
def test_a_size_outside_the_terminal_range_is_refused(pty: Pty, rows: int, cols: int) -> None:
    s = pty(child("size"))
    s.wait_for("ready 24x80")
    with pytest.raises(ValueError):
        s.proc.resize(rows, cols)


# typed-ahead input -----------------------------------------------------------------------


def test_input_typed_before_the_prompt_is_observable(pty: Pty) -> None:
    s = pty(child("typeahead"))
    s.wait_for("booted")
    s.line("early")  # the program has not printed its prompt yet
    s.wait_for("got:'early'")
    assert "pending=6" in s.screen  # "early" and the Enter key were queued before the prompt
    assert s.screen.index("pending=6") < s.screen.index("prompt> ")


def test_stale_input_a_program_flushes_never_reaches_its_read(pty: Pty) -> None:
    s = pty(child("typeahead-flush"))
    s.wait_for("booted")
    s.line("stale")
    s.wait_for("prompt>")  # the screen drops trailing blanks
    assert "pending=6" in s.screen
    s.line("fresh")
    s.wait_for("got:'fresh'")
    assert "got:'stale'" not in s.screen


def test_a_scripted_run_is_the_same_on_twenty_repeats(pty: Pty) -> None:
    screens: set[str] = set()
    for _ in range(20):
        s = pty(child("typeahead"), rows=10, cols=40)
        s.wait_for("booted")
        s.line("early")
        s.wait_for("got:'early'")
        assert s.wait_exit() == 0
        screens.add(s.screen)
    assert len(screens) == 1


# keys: paste, EOF, Ctrl-C and signals --------------------------------------------------------


def test_a_paste_is_bracketed_when_the_program_enabled_the_mode(pty: Pty) -> None:
    s = pty(child("raw"))
    s.wait_for("raw-ready")
    assert s.emulator.bracketed_paste
    s.paste("two\nlines")
    s.wait_for("200~")
    assert "keys=b'\\x1b[200~two\\nlines\\x1b[201~'" in s.screen.replace("\n", "")


def test_a_paste_is_plain_when_the_mode_is_off(pty: Pty) -> None:
    s = pty(child("eof"))
    s.wait_for("type")
    assert not s.emulator.bracketed_paste
    s.paste("plain")
    s.send("\r")
    s.wait_for("line:'plain'")


def test_raw_keys_arrive_unchanged(pty: Pty) -> None:
    s = pty(child("raw"))
    s.wait_for("raw-ready")
    s.send("\x1b[A")
    s.wait_for("keys=b'\\x1b[A'")
    s.send("中")
    s.wait_for("keys=b'\\xe4\\xb8\\xad'")
    s.send("q")
    assert s.wait_exit() == 0


def test_ctrl_d_ends_the_input(pty: Pty) -> None:
    s = pty(child("eof"))
    s.wait_for("type")
    s.line("one")
    s.wait_for("line:'one'")
    s.eof()
    s.wait_for("eof")
    assert s.wait_exit() == 0


def test_ctrl_c_interrupts_the_program(pty: Pty) -> None:
    s = pty(child("sigint"))
    s.wait_for("running")
    s.interrupt()
    s.wait_for("interrupted")
    assert s.wait_exit() == 130


def test_signals_reach_the_process_and_an_exit_status_is_reported(pty: Pty) -> None:
    s = pty(child("signals"))
    s.wait_for("ready")
    s.send_signal(signal.SIGUSR1)
    s.wait_for("got SIGUSR1")
    s.send_signal(signal.SIGTERM)
    s.wait_for("got SIGTERM")
    assert s.wait_exit() == 0


def test_a_status_from_a_signal_is_negative(pty: Pty) -> None:
    s = pty(child("stubborn"))
    s.wait_for("stubborn pid=")
    s.send_signal(signal.SIGQUIT)  # ignored
    s.send_signal(signal.SIGKILL)
    assert s.wait_exit() == -signal.SIGKILL


def test_an_exit_status_and_the_last_output_are_kept(pty: Pty) -> None:
    s = pty(child("exit", "7"))
    assert s.wait_exit() == 7
    assert "bye" in s.screen


def test_a_signal_after_the_program_was_reaped_is_refused(pty: Pty) -> None:
    s = pty(child("exit"))
    s.wait_exit()
    with pytest.raises(ProcessLookupError):
        s.send_signal(signal.SIGTERM)


# bounded waits --------------------------------------------------------------------------


def test_waiting_for_content_that_never_comes_fails_with_the_screen(pty: Pty) -> None:
    s = pty(child("size"))
    s.wait_for("ready")
    with pytest.raises(ScreenTimeout) as info:
        s.wait_for("never printed", timeout=0.3)
    assert "ready 24x80" in str(info.value)
    assert "never printed" in str(info.value)


def test_waiting_for_an_exit_that_never_comes_fails(pty: Pty) -> None:
    s = pty(child("size"))
    s.wait_for("ready")
    with pytest.raises(ScreenTimeout):
        s.wait_exit(timeout=0.3)


def test_waiting_on_a_program_that_ended_says_the_output_ended(pty: Pty) -> None:
    s = pty(child("exit"))
    with pytest.raises(ScreenTimeout, match="the output ended"):
        s.wait_for("never printed", timeout=5)


def test_wait_for_line_needs_the_newline_of_the_line(pty: Pty) -> None:
    s = pty(child("size"))
    s.wait_for_line(r"ready \d+x\d+")  # the child's own line is complete
    s.emulator.feed("partial=12")  # a partial line: the cursor is still on it
    with pytest.raises(ScreenTimeout):
        s.wait_for_line(r"partial=\d+", timeout=0.3)
    s.emulator.feed("\n")
    s.wait_for_line(r"partial=\d+", timeout=0.3)  # complete now


def test_a_predicate_can_wait_on_the_screen(pty: Pty) -> None:
    s = pty(child("lines"), rows=10, cols=40)
    s.wait_for(lambda e: e.lines()[-2] == "done")


# process safety ---------------------------------------------------------------------------


@needs_proc
def test_close_kills_a_program_that_ignores_every_polite_signal(tmp_path: Path) -> None:
    fds = open_fds()
    s = launch(child("stubborn"), home=tmp_path)
    s.wait_for("stubborn pid=")
    pid = s.pid
    s.interrupt()
    s.send_signal(signal.SIGTERM)
    s.send_signal(signal.SIGHUP)
    assert alive(pid)
    s.close()
    assert not alive(pid)
    assert s.proc.returncode == -signal.SIGKILL
    assert open_fds() == fds
    s.close()  # idempotent


@needs_proc
def test_close_kills_the_whole_process_group_it_created(tmp_path: Path) -> None:
    fds = open_fds()
    script = "sleep 1000 & echo grandchild=$!; wait"
    s = launch(["/bin/sh", "-c", script], home=tmp_path, env={"PATH": "/usr/bin:/bin"})
    s.wait_for_line(r"grandchild=\d+")
    match = re.search(r"grandchild=(\d+)", s.screen)
    assert match
    grandchild = int(match.group(1))
    assert alive(grandchild)
    s.close()
    assert not alive(s.pid)
    assert wait_dead(grandchild)
    assert open_fds() == fds


@needs_proc
def test_a_failing_test_body_still_cleans_up(tmp_path: Path) -> None:
    fds = open_fds()
    pids: list[int] = []
    with pytest.raises(RuntimeError, match="the test body failed"):
        with launch(child("stubborn"), home=tmp_path) as s:
            s.wait_for("stubborn pid=")
            pids.append(s.pid)
            raise RuntimeError("the test body failed")
    assert not alive(pids[0])
    assert open_fds() == fds


@needs_proc
def test_a_timed_out_wait_still_cleans_up(tmp_path: Path) -> None:
    fds = open_fds()
    pids: list[int] = []
    with pytest.raises(ScreenTimeout):
        with launch(child("stubborn"), home=tmp_path) as s:
            pids.append(s.pid)
            s.wait_for("never printed", timeout=0.3)
    assert not alive(pids[0])
    assert open_fds() == fds


@needs_proc
def test_a_program_that_cannot_start_leaks_nothing(tmp_path: Path) -> None:
    fds = open_fds()
    with pytest.raises(PtyStartError):
        launch(["/nonexistent/program"], home=tmp_path)
    with pytest.raises(PtyStartError, match="not found"):
        launch(["ls"], home=tmp_path)  # a bare name is looked up only on the PATH in env
    with pytest.raises(PtyStartError):
        launch([sys.executable], home=tmp_path, cwd=tmp_path / "missing")
    assert open_fds() == fds


def test_a_closed_session_refuses_further_io(tmp_path: Path) -> None:
    s = launch(child("size"), home=tmp_path)
    s.close()
    with pytest.raises(ValueError):
        s.send("x")
    with pytest.raises(ValueError):
        s.pump(0.01)


def test_the_environment_is_explicit_and_private(tmp_path: Path) -> None:
    env = base_env(tmp_path / "h", {"EXTRA": "1"})
    assert env["HOME"] == str(tmp_path / "h")
    assert env["PATH"] == ""
    assert env["EXTRA"] == "1"
    assert "USER" not in env


def test_spawn_pty_validates_its_arguments(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        spawn_pty([], env={})
    with pytest.raises(TypeError):
        spawn_pty([sys.executable], env=None)  # type: ignore[arg-type]  # pyright: ignore
    with pytest.raises(TypeError):
        spawn_pty([sys.executable, 3], env={})  # type: ignore[list-item]  # pyright: ignore
    with pytest.raises(PtyStartError):
        spawn_pty([sys.executable, "a\0b"], env={})


def test_the_terminal_is_a_real_one_that_echoes_and_translates(pty: Pty) -> None:
    s = pty(child("eof"))
    s.wait_for("type")
    s.send("typed")
    s.wait_for("typed")  # the line discipline echoes input
    s.send(CTRL_C)
    assert s.wait_exit() != 0


# hardening (review round 1) ---------------------------------------------------------------


@needs_proc
def test_a_master_descriptor_above_1023_still_works(tmp_path: Path) -> None:
    wanted = 1400
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < wanted:
        pytest.skip("the hard descriptor limit is too low")
    opened: list[int] = []
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    try:
        opened = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        assert opened[-1] >= 1024
        with launch(child("size"), home=tmp_path) as s:
            s.wait_for("ready 24x80")
            s.line("size")
            s.wait_for("size 24x80")
    finally:
        for fd in opened:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_concurrent_close_wait_and_signals_are_safe(tmp_path: Path) -> None:
    s = launch(child("stubborn"), home=tmp_path)
    try:
        s.wait_for("stubborn pid=")
        errors: list[BaseException] = []
        waited: list[bool] = []

        def guarded(call: Callable[[], object]) -> Callable[[], None]:
            def run() -> None:
                try:
                    call()
                except BaseException as exc:  # noqa: BLE001 (collected and asserted below)
                    errors.append(exc)

            return run

        calls = [
            lambda: s.proc.close(),
            lambda: s.proc.close(),
            lambda: waited.append(s.proc.wait(5.0)),
            lambda: s.proc.send_signal(signal.SIGUSR1),
        ]
        threads = [threading.Thread(target=guarded(c)) for c in calls]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15.0)
        assert not any(t.is_alive() for t in threads)
        assert errors == []
        assert s.proc.returncode == -signal.SIGKILL
        # close() kills and reaps the leader, so the wait ends True in every interleaving.
        assert waited == [True]
    finally:
        s.close()


def test_the_fixture_finalizer_surfaces_a_close_failure_and_still_closes_the_rest(
    tmp_path: Path,
) -> None:
    a = launch(child("stubborn"), home=tmp_path)
    b = launch(child("stubborn"), home=tmp_path)
    real_close = a.proc.close

    def failing_close() -> None:
        real_close()
        raise PtyCloseError("pid 1 stayed alive")

    a.proc.close = failing_close  # type: ignore[method-assign]  # pyright: ignore
    with pytest.raises(AssertionError, match="stayed alive"):
        finalize_sessions([a, b])
    assert b.proc.closed
    assert b.proc.returncode is not None


def test_the_fixture_finalizer_fails_on_unhandled_output_unless_the_test_opted_out(
    tmp_path: Path,
) -> None:
    s = launch(child("exit"), home=tmp_path)
    s.emulator.unhandled.append("CSI 5;10 r")
    with pytest.raises(AssertionError, match="CSI 5;10 r"):
        finalize_sessions([s])
    assert s.proc.closed
    t = launch(child("exit"), home=tmp_path)
    t.emulator.unhandled.append("CSI 5;10 r")
    t.expect_unhandled = True
    finalize_sessions([t])
    assert t.proc.closed


def test_the_dump_lists_unhandled_sequences(pty: Pty) -> None:
    s = pty(child("size"))
    s.wait_for("ready")
    s.emulator.unhandled.append("CSI 5;10 r")
    assert "CSI 5;10 r" in s.dump()
    s.expect_unhandled = True


def test_a_pty_session_with_unhandled_output_is_visible_in_a_real_run(pty: Pty) -> None:
    s = pty([sys.executable, "-I", "-c", "print('\\x1b[5;10rdone')"])
    s.wait_for("done")
    assert s.emulator.unhandled == ["CSI 5;10 r"]
    s.expect_unhandled = True


def test_an_eio_on_write_is_a_broken_pipe(pty: Pty, monkeypatch: pytest.MonkeyPatch) -> None:
    s = pty(child("exit"))
    s.wait_exit()

    def eio(_fd: int, _data: object) -> int:
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", eio)
        with pytest.raises(BrokenPipeError, match="exited"):
            s.proc.write(b"x")
    assert s.proc.read(1.0) == b""
