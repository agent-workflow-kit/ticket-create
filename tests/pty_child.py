"""A scripted program for the pseudo-terminal harness tests (issue #17).

Run as ``python -I pty_child.py MODE [ARG]``. Every mode talks only to the terminal it
was started on, and prints a line a test can wait for. It never writes outside it.
"""

from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import struct
import sys
import termios
import time
import tty
from types import FrameType


def idle() -> None:
    """Wait for a signal without the ``signal.pause()`` race.

    A signal that lands after Python's check for pending handlers but before ``pause()``
    enters the kernel is not seen until the next one. A short sleep re-checks every tick.
    """
    time.sleep(0.05)


def out(text: str) -> None:
    """Write straight to the terminal, with no Python buffer.

    Signal handlers call this too, possibly while the main flow is inside it. Buffered
    ``sys.stdout`` raises ``RuntimeError: reentrant call`` then (the child died and the test saw
    the output end), and a write system call has no such state.
    """
    data = text.encode()
    while data:
        data = data[os.write(1, data) :]


def tty_size() -> str:
    """The size ``/dev/tty`` reports; opening it proves the pseudo-terminal is controlling."""
    fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    try:
        rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    finally:
        os.close(fd)
    return f"{rows}x{cols}"


def wait_for_input() -> int:
    """Block until a complete line (or any byte, in raw mode) is waiting; return how many bytes."""
    select.select([0], [], [])
    return struct.unpack("i", fcntl.ioctl(0, termios.FIONREAD, b"\0\0\0\0"))[0]


def on_winch(_signum: int, _frame: FrameType | None) -> None:
    out(f"winch {tty_size()}\n")


def mode_size() -> None:
    signal.signal(signal.SIGWINCH, on_winch)
    out(f"ready {tty_size()}\n")
    for line in sys.stdin:
        if line.strip() == "size":
            out(f"size {tty_size()}\n")
        elif line.strip() == "quit":
            return


def mode_lines() -> None:
    for number in range(1, 31):
        out(f"line {number}\n")
    out("x" * 100 + "\n")
    out("done\n")
    sys.stdin.readline()


def mode_typeahead(flush: bool) -> None:
    out("booted\n")
    pending = wait_for_input()  # input typed before the prompt is already queued
    out(f"pending={pending}\n")
    if flush:
        termios.tcflush(0, termios.TCIFLUSH)
    out("prompt> ")
    line = sys.stdin.readline()
    out(f"got:{line.rstrip()!r}\n")


def mode_raw() -> None:
    tty.setraw(0, termios.TCSANOW)
    out("\x1b[?2004h")
    out("raw-ready\r\n")
    while True:
        data = os.read(0, 4096)
        if not data:
            out("raw-eof\r\n")
            return
        out(f"keys={data!r}\r\n")
        if data == b"q":
            return


def mode_eof() -> None:
    out("type\n")
    while True:
        line = sys.stdin.readline()
        if line == "":
            out("eof\n")
            return
        out(f"line:{line.rstrip()!r}\n")


def mode_sigint() -> None:
    try:
        # inside the try: Ctrl-C may arrive as soon as the test sees "running", before the next line
        out("running\n")
        sys.stdin.readline()
    except KeyboardInterrupt:
        out("interrupted\n")
        sys.exit(130)


def mode_signals() -> None:
    def on_usr1(_signum: int, _frame: FrameType | None) -> None:
        out("got SIGUSR1\n")

    def on_term(_signum: int, _frame: FrameType | None) -> None:
        out("got SIGTERM\n")
        sys.exit(0)

    signal.signal(signal.SIGUSR1, on_usr1)
    signal.signal(signal.SIGTERM, on_term)
    out("ready\n")
    while True:
        idle()


def mode_stubborn() -> None:
    """Ignores every polite way of ending it; only SIGKILL works."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_IGN)
    out(f"stubborn pid={os.getpid()}\n")
    while True:
        idle()


def mode_exit() -> None:
    out("bye\n")
    sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)


# --- terminal prompt, restore and editor (issue #30) ----------------------------------

DIRTY_TERMINAL = (
    "\x1b[?2004h\x1b[?1049h\x1b[?1000h\x1b[?1006h\x1b[?25l\x1b[?7l"
    "\x1b[?9h\x1b[?1005h\x1b[?1015h\x1b[?1004h"
)


def pending_bytes() -> int:
    return struct.unpack("i", fcntl.ioctl(0, termios.FIONREAD, b"\0\0\0\0"))[0]


def mode_tc_open() -> None:
    from ticket_create.errors import CliError
    from ticket_create.terminal import open_tty

    try:
        tty = open_tty()
    except CliError as exc:
        out(f"cli-error {exc.code} {exc.exit_code}\n")
        sys.exit(exc.exit_code)
    out("opened\n")
    tty.close()
    tty.close()  # closing twice is fine
    out("closed\n")


def mode_tc_prompt() -> None:
    from ticket_create.terminal import SignalExit, open_tty, prompt, raise_on_signals

    flags = set(sys.argv[2:])
    tty = open_tty()
    question = "Create? [y/N] "
    if "wide" in flags:  # a question exactly as wide as the terminal
        question = "Q" * os.get_terminal_size(tty.fd).columns
    if "raw" in flags:  # no canonical mode, no echo, no signal keys; output stays cooked
        attrs = termios.tcgetattr(tty.fd)
        attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
        termios.tcsetattr(tty.fd, termios.TCSANOW, attrs)
    if "noctl" in flags:  # a terminal that echoes control characters raw (ECHOCTL off)
        attrs = termios.tcgetattr(tty.fd)
        attrs[3] &= ~termios.ECHOCTL
        termios.tcsetattr(tty.fd, termios.TCSANOW, attrs)
    before = termios.tcgetattr(tty.fd)
    out("booted\n")
    if "ahead" in flags:
        out(f"pending={wait_for_input()}\n")
    code = 0
    try:
        with raise_on_signals():
            accepted = prompt(tty, question)
        out(f"accepted={accepted}\n")
        out(f"pending-after={pending_bytes()}\n")
    except SignalExit as exc:
        out(f"signal-exit {exc.code}\n")
        code = exc.code
    finally:
        out(f"restored={termios.tcgetattr(tty.fd) == before}\n")
    sys.exit(code)


def mode_tc_answer() -> None:
    from ticket_create.terminal import SignalExit, open_tty, raise_on_signals, read_answer

    tty = open_tty()
    before = termios.tcgetattr(tty.fd)
    code = 0
    try:
        with raise_on_signals():
            got = read_answer(tty, "Which key? ")
        out(f"answer={got!r}\n")
    except SignalExit as exc:
        out(f"signal-exit {exc.code}\n")
        code = exc.code
    finally:
        out(f"restored={termios.tcgetattr(tty.fd) == before}\n")
    sys.exit(code)


def mode_discard() -> None:
    """The real ``discard`` command with the real prompt; only agent-spawn is a fake (no agent)."""
    from ticket_create import gate, gateway, manage
    from ticket_create.cli import main

    def lookup(argv: list[str], **_kw: object) -> gateway.GatewayResult:
        return gateway.GatewayResult(tuple(argv), 0, '{"agents": []}', "")

    spawn = gate.AgentSpawn(env={}, program="agent-spawn", run=lookup)
    manage.make_spawn = lambda _ctx: spawn  # type: ignore[assignment]
    code = main(["discard", *sys.argv[2:]])
    out(f"exit={code}\n")
    sys.exit(code)


def mode_slow_teardown() -> None:
    """``discard`` or ``prune`` (the rest of argv) against a fake agent-spawn whose teardown never
    ends: it prints ``teardown-started`` and waits, so a test can signal this exact process."""
    import time

    from ticket_create import gate, gateway, manage
    from ticket_create.cli import main

    agent = {
        "agent_id": "ag-abcdefgh",
        "status": "parked",
        "kind": "draft-ticket",
        "labels": [],
        "csession_id": "cs-abcdefgh",
    }

    def run(argv: list[str], **_kw: object) -> gateway.GatewayResult:
        if argv[1] == "show":
            return gateway.GatewayResult(tuple(argv), 0, json.dumps({"agent": agent}), "")
        if argv[1] == "teardown":
            out("teardown-started\n")
            time.sleep(60)
        return gateway.GatewayResult(tuple(argv), 0, '{"agents": []}', "")

    spawn = gate.AgentSpawn(env={}, program="agent-spawn", run=run)
    manage.make_spawn = lambda _ctx: spawn  # type: ignore[assignment]
    code = main(sys.argv[2:])
    out(f"exit={code}\n")
    sys.exit(code)


def mode_tc_session() -> None:
    from ticket_create.terminal import SignalExit, open_tty, terminal_session

    how = sys.argv[2]
    tty = open_tty()
    before = termios.tcgetattr(tty.fd)
    code = 0
    try:
        with terminal_session(tty):
            attrs = termios.tcgetattr(tty.fd)
            attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
            termios.tcsetattr(tty.fd, termios.TCSANOW, attrs)
            out(DIRTY_TERMINAL + "inside\n")
            if how == "raise":
                raise RuntimeError("boom")
            if how == "signal":
                raise SignalExit(143, signal.SIGTERM)
    except RuntimeError:
        out("runtime-error\n")
    except SignalExit as exc:
        code = exc.code
    out(f"restored={termios.tcgetattr(tty.fd) == before}\n")
    sys.exit(code)


def mode_tc_edit() -> None:
    from dataclasses import replace
    from pathlib import Path

    from ticket_create.config import load_config
    from ticket_create.editor import Edited, edit_text
    from ticket_create.terminal import SignalExit, open_tty, raise_on_signals

    home = os.environ["HOME"]
    base = load_config(env={"HOME": home, "XDG_CONFIG_HOME": home + "/.config"}).resolve(None)
    config = replace(base, editor=os.environ.get("TC_EDITOR"), credential_env=("TC_SECRET",))
    tmp_root = Path(os.environ["TC_TMP"])
    tty = open_tty()
    before = termios.tcgetattr(tty.fd)
    out("booted\n")
    code = 0
    try:
        with raise_on_signals():
            result = edit_text(
                config,
                tty=tty,
                tmp_root=tmp_root,
                title="Old title",
                body="old body",
                grace=float(os.environ.get("TC_GRACE", "5")),
            )
        if isinstance(result, Edited):
            out(f"edited title={result.title!r} body={result.body!r}\n")
        else:
            out(f"aborted {result.reason}\n")
    except SignalExit as exc:
        out(f"signal-exit {exc.code}\n")
        code = exc.code
    finally:
        fg = os.tcgetpgrp(tty.fd) == os.getpgrp()
        out(f"restored={termios.tcgetattr(tty.fd) == before} fg-after={fg}\n")
        out(f"leftover={len(os.listdir(tmp_root))}\n")
    sys.exit(code)


def mode_tc_launch() -> None:
    """An interactive draft launch against the fake agent-spawn, on this terminal (issue #25)."""
    from pathlib import Path

    from ticket_create import session, state
    from ticket_create.gate import AgentSpawn
    from ticket_create.session import Launch, LaunchError
    from ticket_create.terminal import SignalExit, open_tty, raise_on_signals

    env = {k: os.environ[k] for k in ("TC_FAKE_SCENARIO", "TC_FAKE_PYTHON")}
    env["PATH"] = ""
    paths = state.ensure_state_dir(os.environ)
    spec = Launch(
        draft_id="0123456789abcdef0123456789abcdef",
        mode="interactive",
        skill="ticket-create:draft-ticket",
        plugin_dirs=(),
        prompt_file=Path("/nonexistent/prompt.md"),
        profile=Path("/nonexistent/profile.json"),
        sandbox="off",
        setting_sources=(),
        env_allowlist=(),
        actor="human:me",
    )
    tty = open_tty()
    before = termios.tcgetattr(tty.fd)
    out("booted\n")
    code = 0
    try:
        with raise_on_signals():
            got = session.launch(
                spec, AgentSpawn(env=env, program=os.environ["TC_PROGRAM"]), paths, tty=tty
            )
        out(f"launched {got.run.outcome} source={got.source} exit={got.exit_code}\n")
    except LaunchError as exc:
        out(f"launch-error {exc.code} no_run={exc.no_run}\n")
        code = exc.exit_code
    except SignalExit as exc:
        out(f"signal-exit {exc.code}\n")
        code = exc.code
    finally:
        fg = os.tcgetpgrp(tty.fd) == os.getpgrp()
        out(f"restored={termios.tcgetattr(tty.fd) == before} fg-after={fg}\n")
        out(f"leftover={len(os.listdir(paths.subdir('results')))}\n")
    sys.exit(code)


def mode_editor() -> None:
    """A fake editor: ``editor MODE [ARG...] PATH`` (the path is always the last argument)."""
    how = sys.argv[2]
    path = sys.argv[-1]
    arg = sys.argv[3] if len(sys.argv) > 4 else ""
    if how == "write":
        with open(path, "w", encoding="utf-8") as f:
            f.write(arg.replace("\\n", "\n"))
    elif how == "inspect":
        mode = oct(os.stat(path).st_mode & 0o777)
        dmode = oct(os.stat(os.path.dirname(path)).st_mode & 0o777)
        fg = os.tcgetpgrp(0) == os.getpgrp()
        own = os.getpgrp() == os.getpid()
        body = (
            f"file={mode} dir={dmode} cred={'TC_SECRET' in os.environ} "
            f"keep={'TC_KEEP' in os.environ} fg={fg} own={own} tty={os.isatty(0)}"
        )
        with open(path, encoding="utf-8") as f:
            initial = f.read().replace("\n", "|")
        with open(path, "w", encoding="utf-8") as f:
            f.write("Inspected\n\n" + f"init={initial} " + body + "\n")
    elif how == "exit":
        sys.exit(int(arg))
    elif how == "die":
        attrs = termios.tcgetattr(0)
        attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
        termios.tcsetattr(0, termios.TCSANOW, attrs)
        out(DIRTY_TERMINAL + "editing\n")
        signal.raise_signal(signal.SIGKILL)
    elif how == "delete":
        os.unlink(path)
    elif how == "truncate":
        open(path, "w").close()
    elif how == "spaces":
        with open(path, "w") as f:
            f.write("   \n\n")
    elif how == "big":
        from ticket_create.artifact import EDITOR_FILE_CAP

        with open(path, "w") as f:
            f.write("T\n\n" + "x" * EDITOR_FILE_CAP)
    elif how == "symlink":
        real = path + ".real"
        with open(real, "w") as f:
            f.write("Linked\n\nbody\n")
        os.unlink(path)
        os.symlink(real, path)
    elif how == "fifo":
        os.unlink(path)
        os.mkfifo(path)
    elif how == "longtitle":
        with open(path, "w") as f:
            f.write("x" * 300 + "\n\nbody\n")
    elif how == "ctrltitle":
        with open(path, "w") as f:
            f.write("bad\x07title\n\nbody\n")
    elif how == "badutf8":
        with open(path, "wb") as f:
            f.write(b"T\n\n\xff\xfe")
    elif how == "bom":
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbfT\n\nbody")
    elif how == "wait-line":
        out("editing\n")
        sys.stdin.readline()
        with open(path, "w") as f:
            f.write("After wait\n\nbody\n")
    elif how == "hold":

        def on_term(_s: int, _f: FrameType | None) -> None:
            out("got SIGTERM\n")
            sys.exit(0)

        def on_hup(_s: int, _f: FrameType | None) -> None:
            out("got SIGHUP\n")
            sys.exit(0)

        def on_int(_s: int, _f: FrameType | None) -> None:
            out("got SIGINT\n")
            sys.exit(130)

        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGHUP, on_hup)
        signal.signal(signal.SIGINT, on_int)
        out(f"editing pid={os.getpid()}\n")
        while True:
            idle()
    elif how == "sigint-disp":
        out(f"sigint-ignored={signal.getsignal(signal.SIGINT) is signal.SIG_IGN}\n")
        sys.stdin.readline()
    elif how == "stop":  # Ctrl-Z in an editor: the whole group stops until a SIGCONT
        signal.raise_signal(signal.SIGTSTP)
        with open(path, "w", encoding="utf-8") as f:
            f.write("After stop\n\nbody\n")
    elif how == "hold-stubborn":
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        out(f"editing pid={os.getpid()}\n")
        while True:
            idle()
    else:
        raise SystemExit(f"unknown editor mode {how}")


# --- review screen layout (issue #31) ---------------------------------------------------


def mode_rv_screen() -> None:
    """Draw one review screen with the real renderer from a JSON file (issue #32).

    The file holds ``items`` (``[label, text]`` pairs), ``facts`` (rows, clipped by the renderer),
    ``prompt`` (the state's closed line) and, optionally, ``ask``: ask it through the real prompt
    and print ``answer=True|False`` (a Ctrl-C prints ``signal-exit 130`` and exits 130).
    """
    import json

    from ticket_create.review import Item, render_screen
    from ticket_create.terminal import SignalExit, open_tty, prompt, window_size

    with open(sys.argv[2], encoding="utf-8") as f:
        spec = json.load(f)
    tty = open_tty()
    rows, cols = window_size(tty)
    items = [Item(label, text) for label, text in spec["items"]]
    line = spec["prompt"]
    drawn = render_screen(tty, items, spec["facts"], lambda _k: line, rows=rows, cols=cols)
    if not spec.get("ask"):
        out(drawn.prompt)
        out(f"\nsize={rows}x{cols}")  # no final newline: the spare row is the last one
        sys.stdin.readline()
        return
    if drawn.answers is not None:  # refused: only these answers count, whatever is typed (never y)
        out(drawn.prompt)
        out(f"\nanswer={sys.stdin.readline().strip() in drawn.answers}\n")
        return
    try:
        accepted = prompt(tty, drawn.prompt)
    except SignalExit as exc:
        out(f"signal-exit {exc.code}\n")
        sys.exit(exc.code)
    out(f"answer={accepted}\n")


def mode_rv_size() -> None:
    from ticket_create.terminal import open_tty, window_size

    tty = open_tty()
    rows, cols = window_size(tty)
    out(f"window={rows}x{cols}\n")
    sys.stdin.readline()


def mode_rv_viewer() -> None:
    """A stand-in for the review loop (issue #35) that drives the viewer API (issue #33).

    Draws the screen from a JSON spec, reads one command line (``y`` accept, ``v`` viewer, ``e``
    and ``o`` clear the seen set, ``w`` the viewer on a layout built for 24x80 whatever the
    terminal is, anything else cancels) and logs what happened to the file ``log``. The answer
    is checked against the size before it counts, as the interface says.
    """
    import json
    import termios

    from ticket_create.review import Item, allocate_rows, render_screen
    from ticket_create.terminal import SignalExit, open_tty, raise_on_signals, window_size
    from ticket_create.viewer import Seen, may_accept, size_guard, view_cut

    with open(sys.argv[2], encoding="utf-8") as f:
        spec = json.load(f)

    def log(text: str) -> None:
        with open(spec["log"], "a", encoding="utf-8") as fh:
            fh.write(text + "\n")

    tty = open_tty()
    attrs = termios.tcgetattr(tty.fd)
    attrs[3] &= ~(termios.ECHO | termios.ECHOCTL)  # a state the viewer changes and must put back
    termios.tcsetattr(tty.fd, termios.TCSANOW, attrs)
    snapshot = termios.tcgetattr(tty.fd)
    items = [Item(label, text) for label, text in spec["items"]]
    seen = Seen()
    last: tuple[int, int] | None = None
    try:
        with raise_on_signals():
            while True:
                rows, cols = window_size(tty)
                size_guard(last, (rows, cols), seen)  # a resize since the last draw clears seen
                last = (rows, cols)

                def closed(k: int) -> str:
                    return f"{k} item(s) are cut. v shows them in full, e edits: " if k else "Ok? "

                drawn = render_screen(tty, items, spec["facts"], closed, rows=rows, cols=cols)
                out(drawn.prompt)  # the caller of render_screen writes the closed line
                log(f"drawn {rows}x{cols} cut={drawn.cut}")
                answer = sys.stdin.readline().strip()
                if not size_guard(last, window_size(tty), seen):
                    log("stale")  # the answer is dropped and the screen is drawn again
                    continue
                if answer == "y":
                    if drawn.answers is None and may_accept(drawn.layout, seen):
                        log("accepted")
                        return
                    log("refused")
                elif answer in ("v", "w"):
                    layout = drawn.layout
                    if answer == "w":
                        layout = allocate_rows(items, 24, 80, fact_rows=3, prompt_rows=1)
                    end = view_cut(tty, layout, seen, rows=rows, cols=cols)
                    log(f"view {end} seen={len(seen)}")
                    if termios.tcgetattr(tty.fd) == snapshot:
                        log("termios-restored")
                elif answer in ("e", "o"):
                    seen.clear()
                    log("cleared")
                else:
                    log("cancelled")
                    return
    except SignalExit as exc:
        log(f"signal-exit {exc.code}")
        if termios.tcgetattr(tty.fd) == snapshot:
            log("termios-restored")
        sys.exit(exc.code)


def mode_emit() -> None:
    """Write the bytes of the file named by argv[2] to the terminal as they are, then a marker.

    The attack corpus uses it to show hostile text (and the sanitized text) on a real
    pseudo-terminal; the file is data and is never interpreted here.
    """
    with open(sys.argv[2], "rb") as handle:
        data = handle.read()
    view = memoryview(data)
    while view:
        view = view[os.write(1, view) :]
    out("\nEND-OF-CASE\n")


MODES = {
    "emit": mode_emit,
    "size": mode_size,
    "lines": mode_lines,
    "typeahead": lambda: mode_typeahead(False),
    "typeahead-flush": lambda: mode_typeahead(True),
    "raw": mode_raw,
    "eof": mode_eof,
    "sigint": mode_sigint,
    "signals": mode_signals,
    "stubborn": mode_stubborn,
    "exit": mode_exit,
    "tc-open": mode_tc_open,
    "tc-prompt": mode_tc_prompt,
    "tc-answer": mode_tc_answer,
    "discard": mode_discard,
    "slow-teardown": mode_slow_teardown,
    "tc-session": mode_tc_session,
    "tc-edit": mode_tc_edit,
    "tc-launch": mode_tc_launch,
    "editor": mode_editor,
    "rv-screen": mode_rv_screen,
    "rv-size": mode_rv_size,
    "rv-viewer": mode_rv_viewer,
}

if __name__ == "__main__":
    MODES[sys.argv[1]]()
