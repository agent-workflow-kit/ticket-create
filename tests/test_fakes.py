"""The fake ticketctl and agent-spawn: scripted exit, stdout, stderr, delay; recorded argv."""

from __future__ import annotations

import json
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from tests import support
from ticket_create import gateway

PLAN = "ticketctl/cli/plan.json"
RESULT = "ticketctl/cli/result.json"


def call(sc: support.Scenario, tool: str, *args: str, **kw):
    return gateway.run([sc.program(tool), *args], env=sc.env(), **kw)


def test_fakebin_scripts_exist_and_are_executable() -> None:
    for tool in support.TOOLS:
        p = support.FAKEBIN / tool
        assert p.is_file() and p.stat().st_mode & 0o111, tool


def test_scripted_exit_stdout_stderr(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", exit=12, stdout="o", stderr="e")
    res = call(sc, "ticketctl", "get", "DEMO-1")
    assert (res.returncode, res.stdout, res.stderr) == (12, "o", "e")


def test_stdout_json_validates_and_round_trips(tmp_path: Path) -> None:
    sample = support.load_sample("ticketctl", "create-ok")
    sc = support.Scenario(tmp_path).add("ticketctl", stdout_json=sample, schema=RESULT)
    res = call(sc, "ticketctl", "create", "--yes", "--json")
    assert gateway.parse_sibling_json(res.stdout, required=("key", "url")) == sample


def test_records_argv_and_stdin_for_every_call(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", times=None)
    sc.add("agent-spawn", times=None)
    gateway.run(
        [sc.program("ticketctl"), "search", "--text-file", "-", "ü $x"], stdin="seed", env=sc.env()
    )
    call(sc, "agent-spawn", "list", "--json")
    [recorded] = sc.calls("ticketctl")
    assert isinstance(recorded.pop("pid"), int)  # the fake's own pid, so a test can end it
    assert recorded == {
        "tool": "ticketctl",
        "argv": ["search", "--text-file", "-", "ü $x"],
        "stdin": "seed",
        "entry": 0,
    }
    assert [c["argv"] for c in sc.calls()] == [
        ["search", "--text-file", "-", "ü $x"],
        ["list", "--json"],
    ]


def test_delay_is_applied(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", delay=0.4)
    start = time.monotonic()
    res = call(sc, "ticketctl", "get", "K-1")
    assert res.ok and time.monotonic() - start >= 0.4


def test_delay_longer_than_timeout_gives_timed_out(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", delay=60, stdout="never")
    res = call(sc, "ticketctl", "get", "K-1", timeout=3)
    assert res.timed_out and res.stdout == ""
    assert [c["argv"] for c in sc.calls()] == [["get", "K-1"]]


def test_entries_answer_in_order_and_are_used_up(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create"], exit=12, stderr="first")
    sc.add("ticketctl", match=["create"], exit=0, stdout="second")
    assert call(sc, "ticketctl", "create").stderr == "first"
    assert call(sc, "ticketctl", "create").stdout == "second"
    third = call(sc, "ticketctl", "create")
    assert third.returncode == 99 and "no scenario entry" in third.stderr


def test_a_first_entry_takes_precedence_over_those_already_scripted(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create"], stdout="earlier")
    sc.add("ticketctl", match=["create"], stdout="priority", first=True)
    assert call(sc, "ticketctl", "create").stdout == "priority"
    assert call(sc, "ticketctl", "create").stdout == "earlier"


def test_match_selects_by_tokens_and_unmatched_call_fails_loudly(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create", "--dry-run"], stdout="plan")
    sc.add("ticketctl", match=["create", "--yes"], stdout="real")
    assert call(sc, "ticketctl", "create", "--yes").stdout == "real"
    assert call(sc, "ticketctl", "create", "--dry-run").stdout == "plan"
    assert call(sc, "ticketctl", "search").returncode == 99


def test_unlimited_entry_answers_repeatedly(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", stdout="x", times=None)
    assert all(call(sc, "ticketctl", "get").stdout == "x" for _ in range(5))


def test_tools_have_separate_scripts(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("agent-spawn", stdout="spawn")
    assert call(sc, "ticketctl", "get").returncode == 99
    assert call(sc, "agent-spawn", "list").stdout == "spawn"


def test_missing_scenario_variable_is_a_loud_failure() -> None:
    env = {"PATH": "", "TC_FAKE_PYTHON": sys.executable}  # no TC_FAKE_SCENARIO
    res = gateway.run([str(support.FAKEBIN / "ticketctl"), "get"], env=env)
    assert res.returncode == 99
    assert "TC_FAKE_SCENARIO" in res.stderr


def test_fake_needs_no_ambient_path_and_prints_no_environment(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", stdout="ok")
    res = call(sc, "ticketctl", "get")
    assert res.ok
    assert set(sc.env()) == {"TC_FAKE_SCENARIO", "TC_FAKE_PYTHON", "PATH"}
    assert sc.env()["PATH"] == ""


def test_concurrent_calls_are_all_recorded_and_use_each_entry_once(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    for i in range(6):
        sc.add("ticketctl", stdout=str(i))
    outs: list[str] = []
    threads = [
        threading.Thread(target=lambda: outs.append(call(sc, "ticketctl", "get").stdout))
        for _ in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outs) == [str(i) for i in range(6)]
    assert len(sc.calls()) == 6


@pytest.mark.parametrize("payload", ["", "{", "[]", "null"])
def test_garbage_output_passes_through_for_the_caller_to_reject(
    tmp_path: Path, payload: str
) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", stdout=payload)
    res = call(sc, "ticketctl", "get")
    with pytest.raises(gateway.SiblingOutputError):
        gateway.parse_sibling_json(res.stdout)


def test_scenario_file_is_plain_json(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", match=["a"], exit=3)
    data = json.loads(sc.path.read_text())
    assert data["ticketctl"][0]["exit"] == 3


# --- argv matching: ordered subcommand prefix, flags by presence, forbid -------


def test_dry_run_entry_does_not_answer_a_call_that_also_passes_yes(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create", "--dry-run"], forbid=["--yes"], stdout="plan", times=None)
    assert call(sc, "ticketctl", "create", "--dry-run").stdout == "plan"
    assert call(sc, "ticketctl", "create", "--dry-run", "--yes").returncode == 99


def test_a_flag_value_that_looks_like_a_subcommand_does_not_match(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", match=["create"], stdout="created", times=None)
    assert call(sc, "ticketctl", "search", "--text", "create").returncode == 99
    assert call(sc, "ticketctl", "create", "--title", "x").stdout == "created"


def test_subcommand_tokens_match_in_order_from_the_start(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add(
        "ticketctl", match=["sprint", "add"], stdout="a", times=None
    )
    assert call(sc, "ticketctl", "sprint", "add", "K-1").stdout == "a"
    assert call(sc, "ticketctl", "add", "sprint").returncode == 99
    assert call(sc, "ticketctl", "get", "sprint", "add").returncode == 99
    assert call(sc, "ticketctl", "sprint").returncode == 99


def test_flags_match_by_presence_in_any_order_and_with_equals(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create", "--json", "--site"], stdout="ok", times=None)
    assert call(sc, "ticketctl", "create", "--site=S", "--json").stdout == "ok"
    assert call(sc, "ticketctl", "create", "--json").returncode == 99


def test_forbid_also_catches_the_equals_form(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", match=["create"], forbid=["--expect-plan"], stdout="x", times=None)
    assert call(sc, "ticketctl", "create", "--expect-plan=abc").returncode == 99


def test_scenario_rejects_malformed_match_and_forbid(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    with pytest.raises(support.ScenarioError):
        sc.add("ticketctl", match=["create", 3])  # type: ignore[list-item]
    with pytest.raises(support.ScenarioError):
        sc.add("ticketctl", forbid="--yes")  # type: ignore[arg-type]


# --- fidelity: newline, stderr, signals, --result-file ----------------------------


def test_json_output_ends_with_a_newline(tmp_path: Path) -> None:
    sample = support.load_sample("ticketctl", "create-ok")
    sc = support.Scenario(tmp_path).add("ticketctl", stdout_json=sample, schema=RESULT)
    res = call(sc, "ticketctl", "create")
    assert res.stdout.endswith("}\n") and not res.stdout.endswith("\n\n")


def test_plain_stdout_is_printed_exactly(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", stdout="no newline")
    assert call(sc, "ticketctl", "get").stdout == "no newline"


def test_stderr_is_written_on_non_zero_exit(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", exit=22, stderr="bad input\n")
    res = call(sc, "ticketctl", "get")
    assert (res.returncode, res.stderr) == (22, "bad input\n")


def test_sigint_exits_130_with_the_interrupted_line_and_no_envelope(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", signal="SIGINT", stdout="never")
    res = call(sc, "ticketctl", "get")
    assert res.returncode == 130
    assert res.stderr == "ticketctl: interrupted\n"
    assert res.stdout == ""


def test_agent_spawn_sigint_and_sigterm_exit_130_and_143(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("agent-spawn", signal="SIGINT", stdout="never")
    sc.add("agent-spawn", signal="SIGTERM", stdout="never")
    first = call(sc, "agent-spawn", "wait", "ag-1")
    second = call(sc, "agent-spawn", "wait", "ag-1")
    assert (first.returncode, first.stderr, first.stdout) == (130, "agent-spawn: interrupted\n", "")
    assert (second.returncode, second.stderr, second.stdout) == (
        143,
        "agent-spawn: interrupted\n",
        "",
    )


def test_ticketctl_does_not_handle_sigterm(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", signal="SIGTERM")
    assert call(sc, "ticketctl", "get").returncode == -15


def test_an_interrupted_call_still_counts_against_times(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("agent-spawn", signal="SIGINT")
    sc.add("agent-spawn", stdout="second")
    assert call(sc, "agent-spawn", "wait", "a").returncode == 130
    assert call(sc, "agent-spawn", "wait", "a").stdout == "second"
    assert [c["entry"] for c in sc.calls()] == [0, 1]


def test_scenario_rejects_an_unknown_signal(tmp_path: Path) -> None:
    with pytest.raises(support.ScenarioError):
        support.Scenario(tmp_path).add("ticketctl", signal="SIGKILL")


@pytest.mark.parametrize("sub", ["launch", "resume", "wait"])
def test_result_file_receives_the_same_json_atomically(tmp_path: Path, sub: str) -> None:
    sample = support.load_sample("agent-spawn", "launch-done")
    sc = support.Scenario(tmp_path)
    sc.add("agent-spawn", stdout_json=sample, schema="agent-spawn/cli/launch.json")
    target = tmp_path / "out" / "result.json"
    target.parent.mkdir()
    res = call(sc, "agent-spawn", sub, "--json", "--result-file", str(target))
    assert res.ok
    assert target.read_text() == res.stdout
    assert json.loads(target.read_text()) == sample
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [p.name for p in target.parent.iterdir()] == ["result.json"]  # no temp file left


def test_result_file_equals_form_and_error_exit(tmp_path: Path) -> None:
    sample = support.load_sample("agent-spawn", "error-lower-refused")
    sc = support.Scenario(tmp_path)
    sc.add("agent-spawn", exit=20, stdout_json=sample, schema="agent-spawn/cli/error.json")
    target = tmp_path / "r.json"
    res = call(sc, "agent-spawn", "launch", f"--result-file={target}")
    assert res.returncode == 20
    assert json.loads(target.read_text()) == sample


def test_result_file_is_only_for_launch_resume_and_wait(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("agent-spawn", stdout="{}")
    target = tmp_path / "r.json"
    call(sc, "agent-spawn", "list", "--result-file", str(target))
    assert not target.exists()


def test_result_file_is_not_written_for_ticketctl_or_empty_output(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add("ticketctl", stdout="{}")
    sc.add("agent-spawn", signal="SIGINT")
    sc.add("agent-spawn")
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    call(sc, "ticketctl", "create", "--result-file", str(a))
    call(sc, "agent-spawn", "wait", "x", "--result-file", str(b))  # interrupted
    call(sc, "agent-spawn", "wait", "x", "--result-file", str(b))  # prints nothing
    assert not a.exists() and not b.exists()


def test_result_file_write_failure_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("agent-spawn", stdout="{}")
    res = call(sc, "agent-spawn", "launch", "--result-file", str(tmp_path / "no" / "dir" / "r"))
    assert res.returncode == 0 and "result-file" in res.stderr


# --- agent-spawn error envelope: allowed only for the documented exits ---------------------


@pytest.mark.parametrize("code", [1, 2, 10, 11, 12, 13, 20, 21])
def test_agent_spawn_error_envelope_is_allowed_for_the_documented_exits(
    tmp_path: Path, code: int
) -> None:
    sample = support.load_sample("agent-spawn", "error-lower-refused")
    support.Scenario(tmp_path).add(
        "agent-spawn", exit=code, stdout_json=sample, schema="agent-spawn/cli/error.json"
    )


@pytest.mark.parametrize("code", [0, 14, 15, 16, 17, 18, 19, 22, 23, 99, 130, 143])
def test_agent_spawn_error_envelope_is_rejected_for_any_other_exit(
    tmp_path: Path, code: int
) -> None:
    sample = support.load_sample("agent-spawn", "error-lower-refused")
    with pytest.raises(support.ScenarioError):
        support.Scenario(tmp_path).add(
            "agent-spawn", exit=code, stdout_json=sample, schema="agent-spawn/cli/error.json"
        )


# --- flags with values before the subcommand fail loudly -----------------------------------


def test_a_flag_with_a_value_before_the_subcommand_fails_loudly_with_exit_99(
    tmp_path: Path,
) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", match=["create"], stdout="created", times=None)
    res = call(sc, "ticketctl", "--site", "S", "create")
    assert res.returncode == 99
    assert "no scenario entry for argv ['--site', 'S', 'create']" in res.stderr
    assert "flags with values must come after the subcommand" in res.stderr
    assert call(sc, "ticketctl", "create", "--site", "S").stdout == "created"
