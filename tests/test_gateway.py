"""Gateway behavior: results never raise on a bad exit, timeouts are reported, env is explicit."""

from __future__ import annotations

import json
import sys
from pathlib import Path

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
    import os
    import time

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


def test_output_cap_truncates_and_flags() -> None:
    res = run_py("print('x' * 100000)", max_output=1000)
    assert res.truncated
    assert len(res.stdout) <= 1000


def test_empty_argv_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        gateway.run([])


def test_argv_must_be_strings() -> None:
    with pytest.raises(TypeError):
        gateway.run([PY, 3])  # type: ignore[list-item]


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
