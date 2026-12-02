"""Gateway behavior: results never raise on a bad exit, timeouts are reported, env is explicit."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ticket_create import gateway

PY = sys.executable


def run_py(code: str, **kwargs):
    # Explicit empty environment: never inherit the ambient one.
    kwargs.setdefault("env", {})
    return gateway.run([PY, "-c", code], **kwargs)


def test_success_returns_exit_stdout_stderr() -> None:
    res = run_py("import sys; print('out'); print('err', file=sys.stderr)")
    assert (res.returncode, res.stdout, res.stderr, res.timed_out) == (0, "out\n", "err\n", False)
    assert res.ok


@pytest.mark.parametrize("code", [1, 2, 13, 22, 255])
def test_nonzero_exit_does_not_raise(code: int) -> None:
    res = run_py(f"raise SystemExit({code})")
    assert res.returncode == code
    assert not res.ok
    assert not res.timed_out


def test_stdin_is_passed_as_text() -> None:
    res = run_py("import sys; sys.stdout.write(sys.stdin.read().upper())", stdin="héllo\n")
    assert res.stdout == "HÉLLO\n"


def test_no_stdin_means_closed_stdin_not_inherited() -> None:
    res = run_py("import sys; print(repr(sys.stdin.read()))")
    assert res.stdout.strip() == "''"


def test_timeout_is_reported_not_raised() -> None:
    res = run_py("import time; print('partial', flush=True); time.sleep(30)", timeout=0.5)
    assert res.timed_out
    assert res.returncode is None
    assert not res.ok
    assert res.stdout == "partial\n"


def test_timeout_kills_the_child_process_group(tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([{PY!r}, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    res = run_py(code, timeout=1.5)
    assert res.timed_out
    pid = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)  # the exact pid recorded by the test
        pytest.fail("grandchild survived the timeout")


def test_missing_program_is_a_result_not_an_exception() -> None:
    res = gateway.run(["/nonexistent/definitely-not-here"], env={})
    assert res.returncode is None
    assert res.not_found
    assert not res.ok
    assert "definitely-not-here" in res.stderr


def test_not_executable_is_a_result() -> None:
    res = gateway.run(["/"], env={})
    assert not res.ok
    assert res.returncode is None


def test_env_is_exactly_what_was_passed() -> None:
    res = run_py(
        "import json, os; print(json.dumps(sorted(os.environ)))",
        env={"TC_ONLY": "1"},
    )
    # The interpreter itself may add LC_CTYPE (locale coercion); nothing inherited appears.
    names = set(json.loads(res.stdout))
    assert "TC_ONLY" in names
    assert names - {"TC_ONLY", "LC_CTYPE"} == set()


def test_cwd_is_honored(tmp_path: Path) -> None:
    res = run_py("import os; print(os.getcwd())", cwd=tmp_path)
    assert Path(res.stdout.strip()).resolve() == tmp_path.resolve()


def test_invalid_utf8_output_is_replaced_not_raised() -> None:
    res = run_py("import sys; sys.stdout.buffer.write(b'a\\xffb')")
    assert res.stdout == "a�b"


def test_output_cap_truncates_flags_and_keeps_draining() -> None:
    # Far above the pipe buffer on both streams: the child must still exit 0, so the
    # pumps keep reading (and discarding) after the cap.
    code = (
        "import sys\n"
        "chunk = 'x' * 65536\n"
        "for _ in range(32):\n"
        "    sys.stdout.write(chunk)\n"
        "    sys.stderr.write(chunk)\n"
    )
    res = run_py(code, max_output=1000, timeout=30)
    assert res.returncode == 0
    assert res.truncated
    assert len(res.stdout) == 1000 and len(res.stderr) == 1000
    assert not res.ok  # truncated output is not a success


def test_empty_argv_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        gateway.run([], env={})


def test_argv_must_be_strings() -> None:
    with pytest.raises(TypeError):
        gateway.run([PY, 3], env={})  # type: ignore[list-item]


def test_env_is_a_required_keyword_with_no_inherit_option() -> None:
    with pytest.raises(TypeError):
        gateway.run([PY, "-c", "pass"])  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        gateway.run([PY, "-c", "pass"], env=None)  # type: ignore[arg-type]


def test_argv_is_never_interpreted_by_a_shell() -> None:
    res = run_py("import sys; print(sys.argv[1:])")
    res2 = gateway.run([PY, "-c", "import sys; print(sys.argv[1])", "$(echo hi); `x`"], env={})
    assert res.ok
    assert res2.stdout.strip() == "$(echo hi); `x`"


# --- tolerant sibling JSON ---------------------------------------------------


def test_parse_ignores_unknown_keys() -> None:
    obj = gateway.parse_sibling_json('{"key": "A-1", "future": [1]}', required=("key",))
    assert obj["key"] == "A-1"


def test_parse_missing_required_key_fails() -> None:
    with pytest.raises(gateway.SiblingOutputError, match="url"):
        gateway.parse_sibling_json('{"key": "A-1"}', required=("key", "url"))


@pytest.mark.parametrize("text", ["", "   ", "not json", "[1]", '"s"', "null", "{", '{"a": 1} x'])
def test_parse_rejects_non_objects_and_garbage(text: str) -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json(text)


def test_parse_rejects_duplicate_keys() -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json('{"a": 1, "a": 2}')


def test_parse_rejects_non_finite_numbers() -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json('{"a": NaN}')


def test_parse_null_required_value_is_present() -> None:
    # A key that is present with a null value is present; schemas decide nullability.
    assert gateway.parse_sibling_json('{"a": null}', required=("a",)) == {"a": None}


@pytest.mark.parametrize("text", ['{"a": 1e999}', '{"a": -1e999}', '{"a": [1E400]}'])
def test_parse_rejects_floats_that_overflow_to_infinity(text: str) -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json(text)


def test_parse_accepts_ordinary_floats() -> None:
    assert gateway.parse_sibling_json('{"a": 1.5e3}') == {"a": 1500.0}


@pytest.mark.parametrize(
    "text",
    [
        '{"a": "\\ud800"}',
        '{"\\udfff": 1}',
        '{"a": ["x", {"b": "\\udc00y"}]}',
    ],
)
def test_parse_rejects_lone_surrogates_in_keys_and_values(text: str) -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json(text)


def test_parse_accepts_a_surrogate_pair_written_as_one_character() -> None:
    assert gateway.parse_sibling_json('{"a": "\\ud83d\\ude00"}') == {"a": "\U0001f600"}


def _nested(depth: int) -> str:
    return '{"a":' * depth + "1" + "}" * depth


def test_parse_accepts_nesting_up_to_64_levels() -> None:
    assert gateway.parse_sibling_json(_nested(64))


def test_parse_rejects_nesting_deeper_than_64_levels() -> None:
    with pytest.raises(gateway.SiblingOutputError, match="deep"):
        gateway.parse_sibling_json(_nested(65))
    with pytest.raises(gateway.SiblingOutputError, match="deep"):
        gateway.parse_sibling_json('{"a":' + "[" * 70 + "]" * 70 + "}")


def test_parse_pathologically_deep_input_is_an_error_not_a_recursion_error() -> None:
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json("[" * 200_000 + "]" * 200_000)
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json('{"a":' * 200_000)


# --- ok means a complete, successful run ------------------------------------


def test_ok_requires_complete_output() -> None:
    base = gateway.GatewayResult(("x",), 0, "", "")
    assert base.ok
    assert not gateway.GatewayResult(("x",), 0, "", "", truncated=True).ok
    assert not gateway.GatewayResult(("x",), 0, "", "", incomplete=True).ok
    assert not gateway.GatewayResult(("x",), 0, "", "", timed_out=True).ok


# --- startup failures are results ---------------------------------------------


@pytest.mark.parametrize("where", ["argv", "env_value", "env_key", "cwd"])
def test_nul_byte_is_a_result_not_a_raise(where: str, tmp_path: Path) -> None:
    argv = [PY, "-c", "pass"]
    env: dict[str, str] = {}
    cwd: str | None = None
    if where == "argv":
        argv.append("a\0b")
    elif where == "env_value":
        env["K"] = "a\0b"
    elif where == "env_key":
        env["K\0"] = "v"
    else:
        cwd = str(tmp_path) + "\0x"
    res = gateway.run(argv, env=env, cwd=cwd)
    assert res.returncode is None
    assert not res.not_found
    assert not res.ok
    assert res.stderr


def test_nul_byte_in_the_program_name_is_a_result() -> None:
    res = gateway.run(["a\0b"], env={})
    assert res.returncode is None and not res.ok


def test_bad_cwd_is_its_own_failure_not_program_not_found(tmp_path: Path) -> None:
    res = gateway.run([PY, "-c", "pass"], env={}, cwd=tmp_path / "missing")
    assert res.returncode is None
    assert not res.not_found
    assert "cwd" in res.stderr and "missing" in res.stderr
    afile = tmp_path / "afile"
    afile.write_text("x")
    res = gateway.run([PY, "-c", "pass"], env={}, cwd=afile)
    assert res.returncode is None and not res.not_found and "cwd" in res.stderr


def test_missing_program_with_a_good_cwd_is_not_found(tmp_path: Path) -> None:
    res = gateway.run(["/nonexistent/prog"], env={}, cwd=tmp_path)
    assert res.not_found


# --- bare names resolve only against the explicit PATH ---------------------------


@pytest.mark.parametrize("env", [{}, {"PATH": ""}])
def test_a_bare_name_is_not_found_without_an_explicit_path(env: dict[str, str]) -> None:
    # ``ls`` exists on every machine this runs on; with no PATH it must still not start.
    res = gateway.run(["ls"], env=env)
    assert res.not_found
    assert res.returncode is None


@pytest.mark.parametrize("path", ["", ".", ":", "relative/dir", ".:"])
def test_a_planted_executable_in_cwd_is_never_run(tmp_path: Path, path: str) -> None:
    marker = tmp_path / "ran"
    plant = tmp_path / "plant"
    plant.write_text(f"#!{PY}\nopen({str(marker)!r}, 'w').write('x')\n")
    plant.chmod(0o755)
    res = gateway.run(["plant"], env={"PATH": path}, cwd=tmp_path)
    assert res.not_found
    assert not marker.exists()


def test_a_bare_name_resolves_against_the_explicit_absolute_path(tmp_path: Path) -> None:
    prog = tmp_path / "hello"
    prog.write_text(f"#!{PY}\nimport sys\nprint('hi', sys.argv[0])\n")
    prog.chmod(0o755)
    res = gateway.run(["hello"], env={"PATH": f"/nonexistent:{tmp_path}"})
    assert res.ok
    assert res.stdout.split()[0] == "hi"


def test_a_non_executable_file_on_path_is_not_found(tmp_path: Path) -> None:
    (tmp_path / "plain").write_text("x")
    res = gateway.run(["plain"], env={"PATH": str(tmp_path)})
    assert res.not_found


# --- process groups -------------------------------------------------------------

GRANDCHILD = (
    "import os, subprocess, sys\n"
    f"g = subprocess.Popen([{PY!r}, '-c', 'import time; time.sleep(30)'])\n"
    "open(sys.argv[1], 'w').write(f'{os.getpid()} {g.pid}')\n"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill 0
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def _wait_gone(pid: int, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def test_a_grandchild_holding_the_pipes_does_not_delay_run_and_is_killed(tmp_path: Path) -> None:
    pidfile = tmp_path / "pids"
    start = time.monotonic()
    res = gateway.run([PY, "-c", GRANDCHILD, str(pidfile)], env={}, timeout=30)
    elapsed = time.monotonic() - start
    leader, grandchild = (int(x) for x in pidfile.read_text().split())
    try:
        assert res.ok and not res.incomplete
        assert elapsed < 20.0, elapsed  # far under the 30 s the grandchild sleeps
        assert _wait_gone(grandchild), "grandchild survived the call"
    finally:
        if _alive(grandchild):
            os.kill(grandchild, 9)  # the exact pid the child recorded
    assert not _alive(leader)


def test_a_grandchild_that_left_the_group_marks_the_result_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "_JOIN_GRACE", 0.3)
    pidfile = tmp_path / "pids"
    code = GRANDCHILD.replace(
        "subprocess.Popen([", "subprocess.Popen(start_new_session=True, args=["
    )
    res = gateway.run([PY, "-c", code, str(pidfile)], env={}, timeout=30)
    leader, grandchild = (int(x) for x in pidfile.read_text().split())
    try:
        assert res.returncode == 0
        assert res.incomplete
        assert not res.ok
    finally:
        if _alive(grandchild):
            os.kill(grandchild, 9)  # the exact pid the child recorded
    assert _wait_gone(grandchild)


class _Alarm(Exception):
    pass


class _AlarmOnceStarted:
    """Arm SIGALRM shortly after the child has written both pids (never before it is running).

    A fixed delay from the test's start flakes under load: the child may not have started by
    then (the pid file is missing) or the alarm may land outside ``run``'s wait. Leaving the
    block stops and joins the thread, so a test that fails early leaves nothing armed.
    """

    def __init__(self, pidfile: Path) -> None:
        self._pidfile = pidfile
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, daemon=True)

    def _work(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not self._stop.is_set():
            try:
                if len(self._pidfile.read_text().split()) == 2:
                    break
            except OSError:
                pass
            self._stop.wait(0.02)
        if not self._stop.is_set():
            signal.setitimer(signal.ITIMER_REAL, 0.05)

    def __enter__(self) -> _AlarmOnceStarted:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(5)


def test_an_exception_during_the_wait_kills_the_group_and_propagates(tmp_path: Path) -> None:
    pidfile = tmp_path / "pids"
    code = GRANDCHILD + "import time\ntime.sleep(60)\n"

    def boom(signum: int, frame: object) -> None:
        raise _Alarm

    old = signal.signal(signal.SIGALRM, boom)
    pids: list[int] = []
    try:
        started = time.monotonic()
        with _AlarmOnceStarted(pidfile), pytest.raises(_Alarm):
            gateway.run([PY, "-c", code, str(pidfile)], env={})
        signal.setitimer(signal.ITIMER_REAL, 0)
        pids = [int(x) for x in pidfile.read_text().split()]
        assert all(_wait_gone(p) for p in pids), "a process of the group survived"
        # far under the 30 s the grandchild sleeps: the group was killed, it did not just end
        assert time.monotonic() - started < 25
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        if pidfile.exists():
            for p in (int(x) for x in pidfile.read_text().split()):
                if _alive(p):
                    os.kill(p, 9)  # the exact pids the child recorded


def test_large_stdin_the_child_never_reads_does_not_hang_or_raise() -> None:
    big = "x" * (8 * 1024 * 1024)
    start = time.monotonic()
    res = run_py("pass", stdin=big, timeout=30)
    assert res.ok
    assert time.monotonic() - start < 25


# --- kill order: the group is signalled while the leader is still unreaped -------------

needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="os.waitid is missing")


def _record_leader_state(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Wrap ``_kill_group``: note whether the leader is still an unreaped child at that moment."""
    states: list[str] = []
    real = gateway._kill_group

    def spy(pid: int) -> None:
        try:
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            states.append("unreaped")
        except ChildProcessError:
            states.append("reaped")
        real(pid)

    monkeypatch.setattr(gateway, "_kill_group", spy)
    return states


@needs_waitid
def test_the_group_is_killed_while_the_exited_leader_is_still_unreaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = _record_leader_state(monkeypatch)
    res = run_py("pass", timeout=30)
    assert res.ok
    assert states == ["unreaped"]


@needs_waitid
def test_the_group_is_killed_before_the_leader_is_reaped_after_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = _record_leader_state(monkeypatch)
    res = run_py("import time; time.sleep(30)", timeout=0.3)
    assert res.timed_out
    assert states == ["unreaped"]


@needs_waitid
def test_the_group_is_killed_before_the_leader_is_reaped_when_the_wait_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = _record_leader_state(monkeypatch)
    pidfile = tmp_path / "pids"

    def boom(signum: int, frame: object) -> None:
        raise _Alarm

    old = signal.signal(signal.SIGALRM, boom)
    try:
        started = time.monotonic()
        code = GRANDCHILD + "import time\ntime.sleep(60)\n"
        with _AlarmOnceStarted(pidfile), pytest.raises(_Alarm):
            gateway.run([PY, "-c", code, str(pidfile)], env={})
        pids = [int(x) for x in pidfile.read_text().split()]
        assert all(_wait_gone(p) for p in pids), "a process of the group survived"
        assert time.monotonic() - started < 25  # far under the 30 s the grandchild sleeps
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        if pidfile.exists():
            for p in (int(x) for x in pidfile.read_text().split()):
                if _alive(p):
                    os.kill(p, 9)  # the exact pids the child recorded
    assert states == ["unreaped"]


def test_without_waitid_the_documented_fallback_order_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_HAS_WAITID", False)
    assert run_py("raise SystemExit(3)", timeout=30).returncode == 3
    assert run_py("import time; time.sleep(30)", timeout=0.3).timed_out


# spawn_pty and PtyProcess failure paths (the harness tests live in test_pty_harness.py) ------


class _StuckPopen:
    """A stand-in leader that never gets reaped (no real process is involved)."""

    pid = 424242
    returncode = None

    def wait(self, timeout: float | None = None) -> int:
        raise subprocess.TimeoutExpired("stuck", timeout or 0.0)


def test_pty_close_closes_the_master_then_reports_a_leader_that_stays_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_kill_group", lambda pid: None)
    master, slave = os.openpty()
    os.close(slave)
    stuck: Any = _StuckPopen()
    proc = gateway.PtyProcess(stuck, master)
    with pytest.raises(gateway.PtyCloseError, match="424242"):
        proc.close()
    assert proc.closed
    with pytest.raises(OSError):
        os.fstat(master)


def test_an_interrupt_between_the_start_and_the_wrapper_kills_and_reaps_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []
    killed: list[int] = []
    real_popen = subprocess.Popen
    real_kill = gateway._kill_group

    class Recording(real_popen):  # type: ignore[type-arg]  # pyright: ignore
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            started.append(self)

    def recording_kill(pid: int) -> None:
        killed.append(pid)
        real_kill(pid)

    def interrupted(*_args: object, **_kwargs: object) -> gateway.PtyProcess:
        raise KeyboardInterrupt

    fds = len(os.listdir("/proc/self/fd"))
    with monkeypatch.context() as patch:
        patch.setattr(gateway.subprocess, "Popen", Recording)
        patch.setattr(gateway, "_kill_group", recording_kill)
        patch.setattr(gateway, "PtyProcess", interrupted)
        with pytest.raises(KeyboardInterrupt):
            gateway.spawn_pty([PY, "-I", "-c", "import time; time.sleep(60)"], env={"PATH": ""})
    assert len(started) == 1
    assert killed == [started[0].pid]
    assert started[0].returncode is not None  # reaped by the handler
    assert not Path(f"/proc/{started[0].pid}").exists()
    assert len(os.listdir("/proc/self/fd")) == fds


# --- signals while a long call runs (the draft launch) ---------------------------------


def _raise_when_ready(ready: Path, *signals: int) -> threading.Thread:
    """Raise each signal in this process once the child is ready and ``run`` has its handlers in.

    The child writes ``ready`` (its own handlers are in); the test then waits, bounded, until
    every signal in ``signals`` has a handler other than the one the caller had when this was
    called, which is how it knows ``run`` installed its routing. Call it from the main thread
    before ``run``.
    """
    before = {sig: signal.getsignal(sig) for sig in signals}

    def routed() -> bool:
        return all(signal.getsignal(sig) is not before[sig] for sig in signals)

    def work() -> None:
        deadline = time.monotonic() + 20
        while not (ready.exists() and routed()) and time.monotonic() < deadline:
            time.sleep(0.02)
        for sig in signals:
            signal.raise_signal(sig)
            time.sleep(0.2)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread


def test_forwarded_signals_reach_the_child_and_the_wait_goes_on(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    seen = tmp_path / "seen"
    code = (
        "import signal, sys, time\n"
        f"def got(n, f):\n    open({str(seen)!r}, 'w').write(str(n)); sys.exit(7)\n"
        "signal.signal(signal.SIGTERM, got)\n"
        f"open({str(ready)!r}, 'w').write('x')\n"
        "time.sleep(30)\n"
    )

    def refuse(signum: int, frame: object) -> None:
        raise AssertionError(f"signal {signum} reached the caller's own handler")

    before = {s: signal.signal(s, refuse) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        thread = _raise_when_ready(ready, signal.SIGINT, signal.SIGTERM)
        res = run_py(
            code,
            timeout=25,
            forward_signals=(signal.SIGTERM, signal.SIGHUP),
            ignore_signals=(signal.SIGINT,),
        )
        thread.join(5)
        assert signal.getsignal(signal.SIGINT) is refuse  # the previous handlers are back
        assert signal.getsignal(signal.SIGTERM) is refuse
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert res.returncode == 7
    assert seen.read_text() == str(int(signal.SIGTERM))
    assert res.forwarded_signal == signal.SIGTERM


def test_an_ignored_signal_is_not_forwarded(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    code = (
        f"import time\nopen({str(ready)!r}, 'w').write('x')\ntime.sleep(1.5)\nprint('finished')\n"
    )
    before = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        thread = _raise_when_ready(ready, signal.SIGINT)
        res = run_py(code, timeout=25, ignore_signals=(signal.SIGINT,))
        thread.join(5)
    finally:
        signal.signal(signal.SIGINT, before)
    assert (res.returncode, res.stdout) == (0, "finished\n")


def test_signal_options_are_restored_when_the_call_cannot_start() -> None:
    before = signal.getsignal(signal.SIGTERM)
    res = gateway.run(["/nonexistent/program"], env={}, forward_signals=(signal.SIGTERM,))
    assert res.not_found
    assert signal.getsignal(signal.SIGTERM) is before


def test_no_forwarded_signal_is_none() -> None:
    assert run_py("pass", forward_signals=(signal.SIGTERM,)).forwarded_signal is None


# --- the window between the start and the wait ---


class _Children:
    """Records the process each patched start made and removes it afterwards, by exact pid."""

    def __init__(self) -> None:
        self.pids: list[int] = []

    def cleanup(self) -> None:
        for pid in self.pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass


@pytest.fixture
def children() -> Any:
    seen = _Children()
    yield seen
    seen.cleanup()


def _raising_handlers(*sigs: int) -> dict[int, Any]:
    def boom(signum: int, frame: object) -> None:
        raise RuntimeError(f"signal {signum} reached the caller's own handler")

    return {sig: signal.signal(sig, boom) for sig in sigs}


def test_a_signal_right_after_the_start_is_forwarded_not_lost(
    monkeypatch: pytest.MonkeyPatch, children: _Children
) -> None:
    """The routing is in place before the child exists: a signal in the window reaches it."""
    real = subprocess.Popen

    class Racing(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            children.pids.append(self.pid)
            signal.raise_signal(signal.SIGTERM)  # runs the handler now, here: the window is exact

    before = _raising_handlers(signal.SIGTERM)
    try:
        monkeypatch.setattr(gateway.subprocess, "Popen", Racing)
        res = run_py("import time; time.sleep(30)", timeout=15, forward_signals=(signal.SIGTERM,))
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert res.returncode == -signal.SIGTERM
    assert res.forwarded_signal == signal.SIGTERM
    assert not res.timed_out


def test_handlers_are_restored_when_installing_them_fails_half_way(
    monkeypatch: pytest.MonkeyPatch, children: _Children
) -> None:
    real_signal = signal.signal
    calls: list[int] = []

    def flaky(signum: int, handler: Any) -> Any:
        if handler is not signal.SIG_IGN and callable(handler) and len(calls) == 1:
            calls.append(signum)
            raise OSError("cannot install")
        if callable(handler) or handler is signal.SIG_IGN:
            calls.append(signum)
        return real_signal(signum, handler)

    real = subprocess.Popen

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            children.pids.append(self.pid)

    before = _raising_handlers(signal.SIGTERM, signal.SIGHUP)
    try:
        monkeypatch.setattr(gateway.subprocess, "Popen", Recording)
        monkeypatch.setattr(signal, "signal", flaky)
        with pytest.raises(OSError, match="cannot install"):
            run_py(
                "import time; time.sleep(30)",
                timeout=15,
                forward_signals=(signal.SIGTERM, signal.SIGHUP),
            )
        monkeypatch.setattr(signal, "signal", real_signal)
        restored = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    finally:
        for sig, handler in before.items():
            real_signal(sig, handler)
    assert getattr(restored[signal.SIGTERM], "__name__", None) == "boom"
    assert getattr(restored[signal.SIGHUP], "__name__", None) == "boom"
    for pid in children.pids:  # nothing was left running (a zombie is not running)
        stat = Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"


def test_a_signal_after_the_leader_is_reaped_signals_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between the reap and the handler restore the group id may be recycled: no signal goes."""
    real = subprocess.Popen
    sent: list[tuple[int, int]] = []
    real_signal_group = gateway._signal_group

    def record(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        real_signal_group(pid, sig)

    class Reaping(real):  # type: ignore[misc, valid-type]
        reaped = False

        def wait(self, timeout: float | None = None) -> int:
            status = super().wait(timeout)
            if not Reaping.reaped:
                Reaping.reaped = True
                signal.raise_signal(
                    signal.SIGTERM
                )  # after the reap, before the restore (synchronous)
            return status

    before = _raising_handlers(signal.SIGTERM)
    try:
        monkeypatch.setattr(gateway.subprocess, "Popen", Reaping)
        monkeypatch.setattr(gateway, "_signal_group", record)
        res = run_py("pass", timeout=15, forward_signals=(signal.SIGTERM,))
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert res.returncode == 0
    assert [s for _pid, s in sent if s == signal.SIGTERM] == []


# --- review fixes: ignored disposition across exec, early-return signals, fallback window ---


def test_an_ignored_signal_is_not_ignored_in_the_child_but_the_caller_survives_it(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    code = (
        "import signal, time\n"
        f"open({str(ready)!r}, 'w').write('x')\n"
        "time.sleep(1.0)\n"
        "print(signal.getsignal(signal.SIGINT) == signal.SIG_IGN)\n"
    )
    before = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        thread = _raise_when_ready(ready, signal.SIGINT)  # SIGINT to ourselves during the run
        res = run_py(code, timeout=25, ignore_signals=(signal.SIGINT,))
        thread.join(5)
    finally:
        signal.signal(signal.SIGINT, before)
    assert (res.returncode, res.stdout) == (0, "False\n")


@pytest.mark.parametrize("failure", [FileNotFoundError("x"), ValueError("x"), OSError("x")])
def test_a_held_signal_is_redelivered_when_the_child_cannot_start(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    seen: list[int] = []

    def caller_handler(signum: int, frame: object) -> None:
        seen.append(signum)

    def failing(*_args: object, **_kwargs: object) -> None:
        signal.raise_signal(
            signal.SIGTERM
        )  # lands while only the router is installed (synchronous)
        raise failure

    before = signal.signal(signal.SIGTERM, caller_handler)
    try:
        monkeypatch.setattr(gateway.subprocess, "Popen", failing)
        res = gateway.run(["/bin/true"], env={}, forward_signals=(signal.SIGTERM,))
        assert signal.getsignal(signal.SIGTERM) is caller_handler
    finally:
        signal.signal(signal.SIGTERM, before)
    assert seen == [signal.SIGTERM]
    assert res.forwarded_signal == signal.SIGTERM


def test_without_waitid_a_signal_between_the_reap_and_done_signals_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_HAS_WAITID", False)
    real = subprocess.Popen
    sent: list[int] = []

    def record(pid: int, sig: int) -> None:
        sent.append(sig)

    class Racing(real):  # type: ignore[misc, valid-type]
        raced = False

        def _handle_exitstatus(self, *args: Any, **kwargs: Any) -> None:
            # called right after the reap, before ``returncode`` is set
            if not Racing.raced:
                Racing.raced = True
                signal.raise_signal(signal.SIGTERM)  # synchronous: the handler has run on return
            super()._handle_exitstatus(*args, **kwargs)  # pyright: ignore[reportAttributeAccessIssue]

    before = _raising_handlers(signal.SIGTERM)
    try:
        monkeypatch.setattr(gateway.subprocess, "Popen", Racing)
        monkeypatch.setattr(gateway, "_signal_group", record)
        res = run_py("pass", timeout=15, forward_signals=(signal.SIGTERM,))
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert res.returncode == 0
    assert signal.SIGTERM not in sent


def test_a_set_cancel_event_ends_the_call_and_kills_the_group(tmp_path: Path) -> None:
    """``cancel`` (how the hook runner stops an async hook) ends the call like a timeout."""
    pidfile = tmp_path / "child.pid"
    code = f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    cancel = threading.Event()
    box: list[gateway.GatewayResult] = []
    worker = threading.Thread(target=lambda: box.append(run_py(code, timeout=60, cancel=cancel)))
    worker.start()
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    pid = int(pidfile.read_text())
    cancel.set()
    worker.join(15)
    assert not worker.is_alive()
    assert box[0].timed_out
    assert box[0].returncode is None
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the cancelled child survived")


def test_an_unset_cancel_event_changes_nothing() -> None:
    res = run_py("print('ok')", timeout=30, cancel=threading.Event())
    assert (res.returncode, res.stdout) == (0, "ok\n")


@pytest.mark.parametrize("timeout", [None, 60.0], ids=["no-timeout", "timeout"])
def test_without_waitid_a_set_cancel_event_ends_the_call_on_a_worker_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: float | None
) -> None:
    monkeypatch.setattr(gateway, "_HAS_WAITID", False)
    pidfile = tmp_path / "child.pid"
    code = f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    cancel = threading.Event()
    box: list[gateway.GatewayResult] = []
    worker = threading.Thread(
        target=lambda: box.append(run_py(code, timeout=timeout, cancel=cancel)), daemon=True
    )
    worker.start()
    pid = 0
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pidfile.exists() and pidfile.read_text():
                pid = int(pidfile.read_text())
                break
            time.sleep(0.02)
        assert pid
        cancel.set()
        worker.join(15)
        assert not worker.is_alive()
        assert box[0].timed_out and box[0].returncode is None
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the cancelled child survived")
    finally:
        cancel.set()
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)  # exactly the pid the child recorded
            except ProcessLookupError:
                pass


def test_without_waitid_an_unset_cancel_event_lets_the_call_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_HAS_WAITID", False)
    box: list[gateway.GatewayResult] = []
    worker = threading.Thread(
        target=lambda: box.append(
            run_py(
                "import time; time.sleep(0.3); print('ok')",
                timeout=None,
                cancel=threading.Event(),
            )
        ),
        daemon=True,
    )
    worker.start()
    worker.join(15)
    assert not worker.is_alive()
    assert (box[0].returncode, box[0].stdout, box[0].timed_out) == (0, "ok\n", False)


def test_without_waitid_a_timeout_still_ends_the_call_with_a_cancel_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_HAS_WAITID", False)
    res = run_py("import time; time.sleep(30)", timeout=1, cancel=threading.Event())
    assert res.timed_out and res.returncode is None
