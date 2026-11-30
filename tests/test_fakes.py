"""The fake ticketctl and agent-spawn: scripted exit, stdout, stderr, delay; recorded argv."""

from __future__ import annotations

import json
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
    assert sc.calls("ticketctl") == [
        {
            "tool": "ticketctl",
            "argv": ["search", "--text-file", "-", "ü $x"],
            "stdin": "seed",
            "entry": 0,
        }
    ]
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
    sc = support.Scenario(tmp_path).add("ticketctl", delay=30, stdout="never")
    res = call(sc, "ticketctl", "get", "K-1", timeout=0.5)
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
    res = gateway.run([str(support.FAKEBIN / "ticketctl"), "get"], env={"PATH": ""})
    assert not res.ok


def test_fake_needs_no_ambient_path_and_prints_no_environment(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path).add("ticketctl", stdout="ok")
    res = call(sc, "ticketctl", "get")
    assert res.ok
    assert set(sc.env()) == {"TC_FAKE_SCENARIO", "TC_FAKE_PYTHON", "PATH"}
    assert sc.env()["PATH"] == ""


def test_concurrent_calls_are_all_recorded_and_use_each_entry_once(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    sc = support.Scenario(tmp_path)
    for i in range(6):
        sc.add("ticketctl", stdout=str(i))
    with ThreadPoolExecutor(6) as pool:
        outs = list(pool.map(lambda _: call(sc, "ticketctl", "get").stdout, range(6)))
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
