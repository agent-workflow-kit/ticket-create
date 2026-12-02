"""The draft session launch: argv, kind check, result file and outcome mapping (issue #25).

Runs against the fake ``agent-spawn`` (by absolute path, with an explicit environment); the
fake's output validates against the pinned schemas.
"""

from __future__ import annotations

import copy
import json
import os
import re
import signal
import sys
import time
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import pytest

from ticket_create import gateway, session, state
from ticket_create.errors import CliError
from ticket_create.gate import AgentLookupError, AgentSpawn
from ticket_create.session import Launch, LaunchError
from ticket_create.terminal import Tty

from .support import Scenario, load_sample

ROOT = Path(__file__).parent.parent
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
DRAFT = "0123456789abcdef0123456789abcdef"
AGENT = "ag-abcdefgh"
LAUNCH_SCHEMA = "agent-spawn/cli/launch.json"
ERROR_SCHEMA = "agent-spawn/cli/error.json"
DRY_SCHEMA = "agent-spawn/cli/launch-dry-run.json"
SHOW_SCHEMA = "agent-spawn/cli/show.json"


# --- builders ----


def make_launch(**kw: Any) -> Launch:
    base: dict[str, Any] = {
        "draft_id": DRAFT,
        "mode": "headless",
        "skill": "ticket-create:draft-ticket",
        "plugin_dirs": (Path("/opt/plugins/bundled"), Path("/opt/plugins/extra")),
        "prompt_file": Path("/state/prompts/p.md"),
        "profile": Path("/opt/plugins/bundled/permission-profile.json"),
        "sandbox": "off",
        "setting_sources": (),
        "env_allowlist": (),
        "actor": "auto:ticket-create",
    }
    base.update(kw)
    return Launch(**base)


@pytest.fixture
def sc(tmp_path: Path) -> Scenario:
    return Scenario(tmp_path)


@pytest.fixture
def paths(tmp_path: Path) -> state.StatePaths:
    return state.ensure_state_dir({"XDG_STATE_HOME": str(tmp_path / "st"), "HOME": str(tmp_path)})


def spawn_for(sc: Scenario, **kw: Any) -> AgentSpawn:
    return AgentSpawn(env=sc.env(), program=sc.program("agent-spawn"), timeout=20.0, **kw)


OUTCOME_EXIT = {
    "done": 0, "blocked": 13, "needs-input": 13, "failed": 18, "exited-unreported": 14,
    "killed": 15, "timeout": 16, "lost": 17, "not-started": 12, "vetoed": 11, "escalated": 13,
}  # fmt: skip
END_REASON = {
    "done": "normal", "blocked": "normal", "needs-input": "normal", "failed": "api_error",
    "exited-unreported": "no_report", "killed": "forwarded_term", "timeout": "timeout",
    "lost": "lost", "not-started": "claude_not_found", "vetoed": "hook_veto",
    "escalated": "hook_escalate",
}  # fmt: skip
WITH_REPORT = {"done", "blocked", "needs-input", "failed"}


def draft_agent() -> dict[str, Any]:
    agent = copy.deepcopy(load_sample("agent-spawn", "launch-done")["agent"])
    agent.update(
        kind="draft-ticket",
        run_kind="draft-ticket",
        labels=["owner=ticket-create", f"draft={DRAFT}"],
    )
    return agent


def done_result(outcome: str = "done", **run_kw: Any) -> dict[str, Any]:
    """The pinned sample with the run's outcome changed (one object for file and stdout)."""
    doc = copy.deepcopy(load_sample("agent-spawn", "launch-done"))
    doc["agent"] = draft_agent()
    run = doc["run"]
    code = OUTCOME_EXIT[outcome]
    launch_phase = outcome in ("not-started", "vetoed", "escalated")
    run.update(
        outcome=outcome,
        exit_code=code,
        end_reason=END_REASON[outcome],
        phase="launch" if launch_phase else "session",
        state="not-started" if launch_phase else "exited" if outcome in WITH_REPORT else outcome,
    )
    if outcome in WITH_REPORT:
        run["report"]["status"] = outcome
    else:
        run["report"] = None
    run.update(run_kw)
    doc.update(outcome=outcome, exit_code=code, end_reason=run["end_reason"], phase=run["phase"])
    return doc


def add_launch(sc: Scenario, doc: dict[str, Any], exit: int = 0, **kw: Any) -> None:
    sc.add(
        "agent-spawn",
        match=["launch"],
        forbid=["--dry-run"],
        exit=exit,
        stdout_json=doc,
        schema=LAUNCH_SCHEMA,
        times=kw.pop("times", 1),
        **kw,
    )


def envelope(code: str = "failed", **kw: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": code,
        "message": "it did not work <b>",
        "reason": None,
        "agent_id": None,
        "tool": "agent-spawn",
        "lower_code": None,
        "lower_error": None,
        "details": None,
        "candidates": [],
        "hook": None,
        "hook_stderr": None,
        "decision_ids": [],
    }
    body.update(kw)
    return {"error": body}


ENVELOPE_CODES = {
    10: "not_found",
    11: "vetoed",
    12: "failed",
    13: "escalated",
    20: "refused",
    21: "ambiguous",
}


def envelope_for(exit_code: int, **kw: Any) -> dict[str, Any]:
    """An error envelope the pinned schema accepts for this exit code."""
    code = ENVELOPE_CODES.get(exit_code, "failed")
    if code == "refused":
        kw.setdefault("reason", "live")
    if code in ("vetoed", "escalated"):
        kw.setdefault("hook", "pre-launch")
    else:
        kw.pop("hook", None)
    if code == "ambiguous":
        kw.setdefault("candidates", ["ag-bcdefghi", "ag-cdefghij"])
    return envelope(code, **kw)


def add_envelope(
    sc: Scenario, match: list[str], forbid: list[str], exit_code: int, **kw: Any
) -> None:
    """An error envelope: schema-checked for a documented exit, plain text otherwise."""
    doc = envelope_for(exit_code, **kw)
    if exit_code in ENVELOPE_CODES:
        sc.add("agent-spawn", match=match, forbid=forbid, exit=exit_code, stdout_json=doc,
               schema=ERROR_SCHEMA)  # fmt: skip
    else:
        sc.add("agent-spawn", match=match, forbid=forbid, exit=exit_code, stdout=json.dumps(doc))


def add_error(sc: Scenario, exit: int, **kw: Any) -> None:
    code = {11: "vetoed", 13: "escalated", 12: "failed", 20: "refused", 21: "ambiguous"}.get(
        exit, "failed"
    )
    sc.add(
        "agent-spawn",
        match=["launch"],
        forbid=["--dry-run"],
        exit=exit,
        stdout_json=envelope(code, **kw),
        schema=ERROR_SCHEMA,
    )


def show_doc(*runs: dict[str, Any]) -> dict[str, Any]:
    done = done_result()
    return {
        "agent": done["agent"],
        "runs": [
            {
                "run": i + 1,
                "csession_id": "cs-abcdefgh",
                "run_kind": "draft-ticket",
                "mode": "headless",
                "promoted": False,
                "auto_resumed": False,
                "adopted_at": "2026-11-03T10:00:00Z",
                "ended_at": "2026-11-03T10:00:00Z",
                "first_working_at": "2026-11-03T10:00:00Z",
                "window": None,
                "outcome": r,
            }
            for i, r in enumerate(runs)
        ],
        "session": None,
        "supervisor": None,
        "third_party_run": False,
        "repo_config_changed": None,
        "warnings": [],
    }


def add_show(sc: Scenario, *runs: dict[str, Any]) -> None:
    sc.add(
        "agent-spawn",
        match=["show", AGENT],
        stdout_json=show_doc(*runs),
        schema=SHOW_SCHEMA,
        times=None,
    )


def dry_plan(**over: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "dry_run": True,
        "resume": False,
        "agent_settings": {
            "kind": "draft-ticket", "mode": "headless", "placement": "window",
            "term_placement": None, "name": None, "repo": None, "worktree": "none",
            "branch": None, "base": None, "ref": None, "detach": False,
            "worktree_name": None, "no_bootstrap": False, "copy_env": False, "cwd": None,
            "labels": [], "skill": "ticket-create:draft-ticket", "has_prompt": True,
            "input_names": [], "plugin_dirs": [], "promote": False, "ephemeral": False,
            "wait": True, "wait_timeout": None,
        },
        "reads_third_party": False,
        "session_plan": {"warnings": [], "profile": {"mcp": "none", "fallback": False}},
        "would_refuse": None,
        "tools": {"claude-session": ["claude-session"], "termctl": None, "wtctl": ["wtctl"]},
        "worktree_plan": None,
        "term_plan": None,
        "session_start_argv": ["claude-session", "start"],
        "hooks": [],
        "warnings": [],
    }  # fmt: skip
    for key, value in over.items():
        if key.startswith("plan_"):
            plan["session_plan"][key[5:]] = value
        elif key == "kind":
            plan["agent_settings"]["kind"] = value
        else:
            plan[key] = value
    return plan


def add_dry(sc: Scenario, **over: Any) -> None:
    sc.add(
        "agent-spawn",
        match=["launch", "--dry-run"],
        stdout_json=dry_plan(**over),
        schema=DRY_SCHEMA,
    )


# --- argv: the interface table ----


def table_flags() -> set[str]:
    """The flags named in the Session launch table of the interface."""
    section = INTERFACE.split("## Session launch")[1].split("ticket-create never passes")[0]
    flags: set[str] = set()
    for line in section.splitlines():
        if line.startswith("| `--"):
            flags |= set(re.findall(r"`(--[a-z-]+)`", line.split("|")[1]))
    return flags


def flags_of(argv: list[str]) -> set[str]:
    return {a for a in argv if a.startswith("--")}


def test_the_headless_argv_is_the_golden_list() -> None:
    argv = session.build_argv(
        make_launch(repo="host.example/group/project"), result_file=Path("/r/f.json")
    )
    assert argv == [
        "launch", "--kind", "draft-ticket", "--mode", "headless", "--wait",
        "--skill", "ticket-create:draft-ticket",
        "--plugin-dir", "/opt/plugins/bundled", "--plugin-dir", "/opt/plugins/extra",
        "--prompt-file", "/state/prompts/p.md",
        "--repo", "host.example/group/project",
        "--worktree", "none", "--cwd", "session-dir",
        "--permission-profile", "/opt/plugins/bundled/permission-profile.json",
        "--sandbox", "off", "--setting-sources", "",
        "--env-allowlist-only", "PATH", "--env-allowlist-only", "HOME",
        "--env-allowlist-only", "USER", "--env-allowlist-only", "LOGNAME",
        "--env-allowlist-only", "SHELL", "--env-allowlist-only", "LANG",
        "--env-allowlist-only", "TERM", "--env-allowlist-only", "TZ",
        "--env-allowlist-only", "LC_ALL",
        "--no-implicit-done", "--no-promote",
        "--label", "owner=ticket-create", "--label", f"draft={DRAFT}",
        "--label", "repo=host.example/group/project",
        "--actor", "auto:ticket-create",
        "--result-file", "/r/f.json", "--json",
    ]  # fmt: skip


def test_the_interactive_argv_is_the_golden_list_with_every_optional_flag() -> None:
    argv = session.build_argv(
        make_launch(
            mode="interactive",
            actor="human:me",
            input_file=Path("/state/tmp/template-x/template.md"),
            setting_sources=("user", "project"),
            env_allowlist=("MY_VAR", "PATH"),
            model="some-model",
            timeout_s=90,
            plugin_dirs=(Path("/opt/p"),),
        ),
        result_file=Path("/r/f.json"),
    )
    assert argv == [
        "launch", "--kind", "draft-ticket", "--mode", "interactive", "--placement", "here",
        "--skill", "ticket-create:draft-ticket", "--plugin-dir", "/opt/p",
        "--prompt-file", "/state/prompts/p.md",
        "--input-file", "/state/tmp/template-x/template.md",
        "--worktree", "none",
        "--permission-profile", "/opt/plugins/bundled/permission-profile.json",
        "--sandbox", "off", "--setting-sources", "user,project",
        "--env-allowlist-only", "PATH", "--env-allowlist-only", "HOME",
        "--env-allowlist-only", "USER", "--env-allowlist-only", "LOGNAME",
        "--env-allowlist-only", "SHELL", "--env-allowlist-only", "LANG",
        "--env-allowlist-only", "TERM", "--env-allowlist-only", "TZ",
        "--env-allowlist-only", "LC_ALL", "--env-allowlist-only", "MY_VAR",
        "--model", "some-model", "--timeout", "90s", "--no-promote",
        "--label", "owner=ticket-create", "--label", f"draft={DRAFT}",
        "--actor", "human:me",
        "--result-file", "/r/f.json", "--json",
    ]  # fmt: skip


def test_the_launch_flags_equal_the_interface_table() -> None:
    full = {
        "input_file": Path("/t/template.md"), "repo": "h.example/p", "model": "m", "timeout_s": 5,
        "cwd": "session-dir",
    }  # fmt: skip
    used: set[str] = set()
    for mode in ("interactive", "headless"):
        used |= flags_of(
            session.build_argv(make_launch(mode=mode, **full), result_file=Path("/r/f.json"))
        )
    used |= flags_of(
        session.build_argv(
            make_launch(mode="interactive", placement="window", term_placement="side", **full),
            result_file=Path("/r/f.json"),
        )
    )
    expected = table_flags()
    assert used == expected
    for never in ("--ephemeral", "--wait-timeout", "--yes", "--force", "--override-escalation"):
        assert never not in used


def test_the_kind_check_argv_has_dry_run_and_no_result_file() -> None:
    argv = session.build_argv(make_launch(), dry_run=True)
    assert "--dry-run" in argv and "--result-file" not in argv and argv[-1] == "--json"
    with pytest.raises(ValueError):
        session.build_argv(make_launch(), dry_run=True, result_file=Path("/r/f"))
    with pytest.raises(ValueError):
        session.build_argv(make_launch())


@pytest.mark.parametrize(
    ("mode", "cwd", "caller", "expected"),
    [
        ("interactive", None, None, None),
        ("headless", None, None, "session-dir"),
        ("interactive", "session-dir", None, "session-dir"),
        ("headless", "caller", Path("/work/here"), "/work/here"),
        ("interactive", "caller", Path("/work/here"), "/work/here"),
    ],
)
def test_the_cwd_default_and_the_config_override(
    mode: str, cwd: str | None, caller: Path | None, expected: str | None
) -> None:
    argv = session.build_argv(
        make_launch(mode=mode, cwd=cwd, caller_cwd=caller), result_file=Path("/r/f")
    )
    got = argv[argv.index("--cwd") + 1] if "--cwd" in argv else None
    assert got == expected


@pytest.mark.parametrize(
    "change",
    [
        {"skill": "-bad"}, {"skill": "a b"}, {"skill": "x\n"},
        {"prompt_file": Path("relative/p.md")}, {"prompt_file": Path("/a/../b")},
        {"profile": Path("-/x")}, {"plugin_dirs": (Path("rel"),)},
        {"sandbox": "maybe"}, {"setting_sources": ("user", "all")},
        {"env_allowlist": ("1BAD",)}, {"env_allowlist": ("A=B",)}, {"env_allowlist": ("A\n",)},
        {"model": "--model"}, {"model": "-x"}, {"model": "a\nb"}, {"model": ""},
        {"timeout_s": 0}, {"timeout_s": -1},
        {"timeout_s": float("inf")}, {"timeout_s": float("nan")},
        {"repo": "Host/x"}, {"repo": "h.example/p\n"}, {"repo": "--x"},
        {"actor": "robot:x"}, {"actor": "human:a\n"},
        {"timeout_s": True}, {"prompt_file": Path("/a/b\rc")}, {"prompt_file": Path("/a/b\x1bc")},
        {"prompt_file": Path("/a/b\x7fc")}, {"plugin_dirs": (Path("/a/\tb"),)},
        {"draft_id": "abc"}, {"mode": "window"},
        {"cwd": "caller"}, {"cwd": "elsewhere"}, {"caller_cwd": Path("-x"), "cwd": "caller"},
    ],
)  # fmt: skip
def test_every_value_is_checked_against_its_grammar(change: dict[str, Any]) -> None:
    with pytest.raises((CliError, ValueError)):
        session.build_argv(make_launch(**change), result_file=Path("/r/f"))


def test_a_value_error_for_a_config_value_is_invalid_config_naming_the_key() -> None:
    with pytest.raises(CliError) as caught:
        session.build_argv(make_launch(model="-x"), result_file=Path("/r/f"))
    assert caught.value.code == "invalid_config"
    assert caught.value.details == {"config_key": "model"}


def test_fractional_timeouts_use_milliseconds() -> None:
    argv = session.build_argv(make_launch(timeout_s=1.5), result_file=Path("/r/f"))
    assert argv[argv.index("--timeout") + 1] == "1500ms"


def test_decision_ids_are_forwarded_in_order_before_the_actor() -> None:
    argv = session.build_argv(
        make_launch(decision_ids=("dec-1", "ns:two")), result_file=Path("/r/f")
    )
    tail = argv[argv.index("--decision-id") :]
    assert tail[:4] == ["--decision-id", "dec-1", "--decision-id", "ns:two"]
    assert tail[4] == "--actor"
    plain = session.build_argv(make_launch(), result_file=Path("/r/f"))
    assert "--decision-id" not in plain


@pytest.mark.parametrize("bad", ["", "-x\n", "a b", "x" * 129, "ok\n"])
def test_a_decision_id_that_fails_its_grammar_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        session.build_argv(make_launch(decision_ids=(bad,)), result_file=Path("/r/f"))


def test_more_decision_ids_than_the_limit_are_refused() -> None:
    ids = tuple(f"d{i}" for i in range(17))
    with pytest.raises(ValueError):
        session.build_argv(make_launch(decision_ids=ids), result_file=Path("/r/f"))


def test_the_kind_check_argv_carries_the_decision_ids_too() -> None:
    argv = session.build_argv(make_launch(decision_ids=("d1",)), dry_run=True)
    assert argv[argv.index("--decision-id") + 1] == "d1"


def test_hostile_text_cannot_be_an_argument_value_by_construction() -> None:
    """The only free text of a launch is a path or a name that passed a grammar."""
    argv = session.build_argv(make_launch(), result_file=Path("/r/f"))
    assert all("\n" not in a and "\0" not in a for a in argv)


# --- the environment ----


def test_the_session_env_copies_only_named_variables_without_credentials() -> None:
    env = {
        "PATH": "/bin", "HOME": "/h", "TERM": "xterm", "LC_ALL": "C", "MY_VAR": "1",
        "TICKETCTL_TOKEN": "secret", "ANTHROPIC_API_KEY": "key", "EDITOR": "vi", "SHELL": "/bin/sh",
        "XDG_STATE_HOME": "/s",
    }  # fmt: skip
    got = session.session_env(
        env, extra_names=("MY_VAR", "TICKETCTL_TOKEN"), credential_env=("TICKETCTL_TOKEN",)
    )
    assert got == {
        "PATH": "/bin", "HOME": "/h", "TERM": "xterm", "LC_ALL": "C", "MY_VAR": "1",
        "SHELL": "/bin/sh", "XDG_STATE_HOME": "/s",
    }  # fmt: skip


def test_the_token_like_variable_is_removed_and_not_named_in_the_argv(sc: Scenario) -> None:
    """V-6 (ours): the token never reaches agent-spawn and the argv names only the allowlist."""
    env = session.session_env(
        {"PATH": "", "TICKETCTL_TOKEN": "secret"}, credential_env=("TICKETCTL_TOKEN",)
    )
    assert "TICKETCTL_TOKEN" not in env
    assert "TICKETCTL_TOKEN" not in session.build_argv(make_launch(), result_file=Path("/r/f"))


# --- the kind check ----


def test_a_passing_kind_check_returns_no_warnings_and_passes_no_result_file(sc: Scenario) -> None:
    add_dry(sc)
    assert session.kind_check(make_launch(), spawn_for(sc)) == session.KindCheck()
    argv = sc.calls("agent-spawn")[0]["argv"]
    assert "--dry-run" in argv and "--result-file" not in argv


def test_inherited_mcp_is_the_warning_mcp_inherited_not_a_failure(sc: Scenario) -> None:
    add_dry(sc, plan_profile={"mcp": "inherit", "fallback": False})
    result = session.kind_check(make_launch(), spawn_for(sc))
    assert [w["code"] for w in result.warnings] == ["mcp_inherited"]


@pytest.mark.parametrize(
    ("over", "signal_name"),
    [
        ({"kind": "draft-tickets"}, "wrong_kind"),
        ({"kind": None}, "wrong_kind"),
        ({"reads_third_party": True}, "reads_third_party"),
        ({"would_refuse": "third_party_cwd"}, "would_refuse"),
        ({"warnings": ["unknown kind"]}, "warnings"),
        ({"plan_warnings": ["unknown kind"]}, "warnings"),
        ({"plan_profile": {"mcp": "none", "fallback": True}}, "fallback"),
    ],
)
def test_a_misspelled_kind_exits_zero_with_signals_and_is_refused(
    sc: Scenario, over: dict[str, Any], signal_name: str
) -> None:
    add_dry(sc, **over)
    with pytest.raises(LaunchError) as caught:
        session.kind_check(make_launch(), spawn_for(sc))
    err = caught.value
    assert (err.code, err.exit_code, err.no_run) == ("lower_failed", 12, True)
    assert err.details["tool"] == "agent-spawn"
    assert err.details["lower_error"]["reason"] == signal_name


def test_a_plan_without_session_plan_warnings_is_refused(sc: Scenario) -> None:
    plan = dry_plan()
    del plan["session_plan"]["warnings"]
    sc.add("agent-spawn", match=["launch", "--dry-run"], stdout_json=plan, schema=DRY_SCHEMA)
    with pytest.raises(LaunchError):
        session.kind_check(make_launch(), spawn_for(sc))


@pytest.mark.parametrize(
    ("exit_code", "code", "outer"),
    [(11, "vetoed", 11), (13, "escalated", 13), (12, "lower_failed", 12), (20, "lower_failed", 12),
     (21, "lower_failed", 12), (10, "lower_failed", 12), (2, "lower_failed", 12)],
)  # fmt: skip
def test_kind_check_exit_codes_map_like_the_pre_run_errors(
    sc: Scenario, exit_code: int, code: str, outer: int
) -> None:
    add_envelope(sc, ["launch", "--dry-run"], [], exit_code, hook="pre-launch", agent_id=None)
    with pytest.raises(LaunchError) as caught:
        session.kind_check(make_launch(), spawn_for(sc))
    assert (caught.value.code, caught.value.exit_code, caught.value.no_run) == (code, outer, True)


def test_a_kind_check_with_unreadable_output_or_a_missing_program_is_refused(
    sc: Scenario, tmp_path: Path
) -> None:
    sc.add("agent-spawn", match=["launch", "--dry-run"], stdout="not json\n")
    with pytest.raises(LaunchError) as caught:
        session.kind_check(make_launch(), spawn_for(sc))
    assert caught.value.code == "lower_failed"
    gone = AgentSpawn(env=sc.env(), program="/nonexistent/agent-spawn")
    with pytest.raises(LaunchError) as missing:
        session.kind_check(make_launch(), gone)
    assert missing.value.code == "tool_missing" and missing.value.details["tool"] == "agent-spawn"


# --- the result file placeholder ----


def test_the_result_path_is_a_private_placeholder_removed_afterwards(
    paths: state.StatePaths,
) -> None:
    with session.result_path(paths, DRAFT) as path:
        assert path.parent == paths.subdir("results")
        assert path.name.startswith(f"{DRAFT}.") and path.suffix == ".json"
        info = os.lstat(path)
        assert oct(info.st_mode & 0o777) == "0o600" and info.st_size == 0
        assert oct(os.stat(path.parent).st_mode & 0o777) == "0o700"
    assert not path.exists()


def test_two_result_paths_differ_and_a_bad_draft_id_is_refused(paths: state.StatePaths) -> None:
    with session.result_path(paths, DRAFT) as a, session.result_path(paths, DRAFT) as b:
        assert a != b
    with pytest.raises(ValueError):
        with session.result_path(paths, "../x"):
            pass


def test_a_missing_results_directory_is_an_internal_error_before_any_launch(
    paths: state.StatePaths,
) -> None:
    os.rmdir(paths.subdir("results"))
    with pytest.raises(state.StateError):
        with session.result_path(paths, DRAFT):
            pass


def test_a_results_directory_with_a_loose_mode_is_tightened(paths: state.StatePaths) -> None:
    os.chmod(paths.subdir("results"), 0o755)
    with session.result_path(paths, DRAFT):
        assert oct(os.stat(paths.subdir("results")).st_mode & 0o777) == "0o700"


# --- headless launches ----


def run_headless(sc: Scenario, paths: state.StatePaths, **kw: Any) -> session.Launched:
    return session.launch(make_launch(**kw), spawn_for(sc), paths)


def test_a_done_run_comes_from_the_result_file_with_its_report(
    sc: Scenario, paths: state.StatePaths
) -> None:
    add_launch(sc, done_result())
    got = run_headless(sc, paths)
    assert got.agent_id == AGENT and got.source == "result_file" and got.exit_code == 0
    assert (got.run.outcome, got.run.phase, got.run.end_reason) == ("done", "session", "normal")
    assert got.run.report is not None and got.run.report.status == "done"
    assert got.run.report.implicit is False
    assert got.run.first_working_at == "2026-11-03T10:00:00Z"
    call = sc.calls("agent-spawn")[0]["argv"]
    assert "--wait" in call and "--no-implicit-done" in call
    assert call[call.index("--result-file") + 1].startswith(str(paths.subdir("results")))
    assert list(paths.subdir("results").iterdir()) == []


@pytest.mark.parametrize(
    ("outcome", "code"),
    [("exited-unreported", 14), ("killed", 15), ("timeout", 16), ("lost", 17), ("failed", 18),
     ("blocked", 13), ("needs-input", 13)],
)  # fmt: skip
def test_a_headless_wait_exit_equals_the_runs_outcome_code(
    sc: Scenario, paths: state.StatePaths, outcome: str, code: int
) -> None:
    """V-17: the exit code of ``launch --wait`` is the run's outcome code."""
    add_launch(sc, done_result(outcome), exit=code)
    got = run_headless(sc, paths)
    assert (got.run.outcome, got.exit_code, got.run.exit_code) == (outcome, code, code)


def test_the_result_file_with_dry_run_falls_back_to_show(
    sc: Scenario, paths: state.StatePaths
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=0,
           stdout_json=dry_plan(), schema=DRY_SCHEMA)  # fmt: skip
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result()["run"])
    got = run_headless(sc, paths)
    assert (got.source, got.agent_id, got.run.outcome) == ("show", AGENT, "done")
    assert [c["argv"][0] for c in sc.calls("agent-spawn")] == ["launch", "list", "show"]


def test_the_result_file_with_run_null_falls_back_to_show_by_the_agent_in_the_file(
    sc: Scenario, paths: state.StatePaths
) -> None:
    doc = done_result()
    doc.update(run=None, phase=None, outcome=None, end_reason=None, exit_code=None)
    add_launch(sc, doc)
    add_show(sc, done_result()["run"])
    got = run_headless(sc, paths)
    assert (got.source, got.agent_id) == ("show", AGENT)
    assert [c["argv"][0] for c in sc.calls("agent-spawn")] == ["launch", "show"]


def test_a_missing_result_file_falls_back_to_show(sc: Scenario, paths: state.StatePaths) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=14, stdout="")
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result("exited-unreported")["run"])
    got = run_headless(sc, paths)
    assert (got.source, got.run.outcome, got.exit_code) == ("show", "exited-unreported", 14)


@pytest.mark.parametrize("text", ["not json\n", "[1, 2]\n", '{"agent": 1}\n', '{"a": 1, "a": 2}\n'])
def test_an_unreadable_result_file_falls_back_to_show(
    sc: Scenario, paths: state.StatePaths, text: str
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=0, stdout=text)
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result()["run"])
    assert run_headless(sc, paths).source == "show"


def test_a_result_file_over_the_cap_is_unusable(sc: Scenario, paths: state.StatePaths) -> None:
    big = '{"agent": {"agent_id": "' + "x" * (session.RESULT_CAP + 10) + '"}}\n'
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=0, stdout=big)
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result()["run"])
    assert run_headless(sc, paths).source == "show"


def _swap_after_run(sc: Scenario, swap: Any) -> AgentSpawn:
    """A spawn whose run is the gateway's, then changes the result path as an attacker would."""

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        done = gateway.run(argv, **kw)
        if "--result-file" in argv:  # the launch, not the show or list that follows
            swap(Path(argv[argv.index("--result-file") + 1]))
        return done

    return spawn_for(sc, run=run)


def test_a_symlink_put_in_the_result_files_place_is_never_followed(
    sc: Scenario, paths: state.StatePaths, tmp_path: Path
) -> None:
    add_launch(sc, done_result("failed"), exit=18)
    decoy = tmp_path / "decoy.json"
    decoy.write_text(json.dumps(done_result()))

    def swap(path: Path) -> None:
        os.unlink(path)
        os.symlink(decoy, path)

    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result("failed")["run"])
    got = session.launch(make_launch(), _swap_after_run(sc, swap), paths)
    assert (got.source, got.run.outcome) == ("show", "failed")  # the decoy said done
    assert decoy.exists()


def test_a_result_file_replaced_by_a_directory_or_fifo_is_unusable(
    sc: Scenario, paths: state.StatePaths
) -> None:
    add_launch(sc, done_result())

    def swap(path: Path) -> None:
        os.unlink(path)
        os.mkfifo(path)

    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result()["run"])
    assert session.launch(make_launch(), _swap_after_run(sc, swap), paths).source == "show"


def test_agent_spawn_replacing_the_placeholder_is_the_normal_path(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: list[int] = []

    def peek(path: Path) -> None:
        seen.append(os.lstat(path).st_size)

    add_launch(sc, done_result())
    got = session.launch(make_launch(), _swap_after_run(sc, peek), paths)
    assert got.source == "result_file" and seen[0] > 0


def test_a_result_file_that_cannot_be_written_is_only_a_warning_and_show_is_used(
    sc: Scenario, paths: state.StatePaths
) -> None:
    """V-7: the placeholder stays empty when agent-spawn cannot write; the exit is unchanged."""
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=14, stdout="",
           stderr="warning: --result-file not written\n")  # fmt: skip
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result("exited-unreported")["run"])
    assert run_headless(sc, paths).run.outcome == "exited-unreported"


def test_show_with_a_live_last_run_is_not_a_result(sc: Scenario, paths: state.StatePaths) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=14, stdout="")
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    doc = show_doc(done_result()["run"])
    doc["runs"][0]["outcome"] = None
    sc.add("agent-spawn", match=["show", AGENT], stdout_json=doc, schema=SHOW_SCHEMA)
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert caught.value.no_run is False and caught.value.agent_id == AGENT


def test_a_lookup_error_in_the_fallback_is_lower_failed(
    sc: Scenario, paths: state.StatePaths
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=14, stdout="")
    sc.add("agent-spawn", match=["list"], exit=12, stdout="")
    with pytest.raises(AgentLookupError) as caught:
        run_headless(sc, paths)
    assert (caught.value.code, caught.value.exit_code) == ("lower_failed", 12)


def test_no_agent_and_no_result_leaves_an_orphan_error(
    sc: Scenario, paths: state.StatePaths
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=14, stdout="")
    sc.add(
        "agent-spawn",
        match=["list"],
        stdout_json={"agents": []},
        schema="agent-spawn/cli/list.json",
    )
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert caught.value.no_run is False and caught.value.code == "lower_failed"


# --- pre-run errors ----


@pytest.mark.parametrize(
    ("exit_code", "code", "outer"),
    [(11, "vetoed", 11), (13, "escalated", 13), (12, "lower_failed", 12), (20, "lower_failed", 12),
     (21, "lower_failed", 12), (10, "lower_failed", 12), (2, "lower_failed", 12),
     (1, "lower_failed", 12)],
)  # fmt: skip
def test_exits_that_produced_no_run_follow_the_pre_run_table(
    sc: Scenario, paths: state.StatePaths, exit_code: int, code: str, outer: int
) -> None:
    add_envelope(sc, ["launch"], ["--dry-run"], exit_code, agent_id=AGENT, hook="pre-launch")
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    err = caught.value
    assert (err.code, err.exit_code, err.no_run, err.agent_id) == (code, outer, True, AGENT)
    assert [c["argv"][0] for c in sc.calls("agent-spawn")] == ["launch"]  # no show, no list
    if code in ("vetoed", "escalated"):
        assert err.details["hook"] == "pre-launch"
    assert err.details["lower_error"]["message"] == "it did not work <b>"


@pytest.mark.parametrize("exit_code", [129, 130, 143])
def test_a_signal_exit_with_no_envelope_may_have_a_session(
    sc: Scenario, paths: state.StatePaths, exit_code: int
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=exit_code, stdout="")
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert (caught.value.code, caught.value.no_run) == ("lower_failed", False)


@pytest.mark.parametrize("exit_code", [129, 130, 143])
def test_a_signal_exit_with_an_envelope_is_never_a_pre_run_error(
    sc: Scenario, paths: state.StatePaths, exit_code: int
) -> None:
    """The interface: an agent-spawn ended by a signal is never a pre-run error."""
    add_envelope(sc, ["launch"], ["--dry-run"], 12, agent_id=AGENT)
    sc._entries["agent-spawn"][-1]["exit"] = exit_code  # type: ignore[attr-defined]
    sc.write()
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert (caught.value.no_run, caught.value.agent_id) == (False, AGENT)
    assert caught.value.code == "lower_failed"


@pytest.mark.parametrize("exit_code", [14, 15, 16, 17, 18])
def test_an_outcome_exit_with_an_error_envelope_may_have_a_session(
    sc: Scenario, paths: state.StatePaths, exit_code: int
) -> None:
    """Exits 14 to 18 are run outcomes: the caller must never delete the draft for them."""
    add_envelope(sc, ["launch"], ["--dry-run"], exit_code, agent_id=AGENT)
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert (caught.value.code, caught.value.no_run, caught.value.agent_id) == (
        "lower_failed",
        False,
        AGENT,
    )


@pytest.mark.parametrize("exit_code", [14, 15, 16, 17, 18])
def test_a_launch_phase_run_with_an_outcome_exit_is_not_a_pre_run_error(
    sc: Scenario, paths: state.StatePaths, exit_code: int
) -> None:
    add_launch(sc, done_result("not-started"), exit=exit_code)
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert (caught.value.code, caught.value.no_run) == ("lower_failed", False)


def _run_returning(code: int, stdout: str = "", doc: dict[str, Any] | None = None) -> Any:
    """A spawn ``run`` that writes ``doc`` as the result file and returns ``code``, ``stdout``."""

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        if doc is not None and "--result-file" in argv:
            Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(doc))
        return gateway.GatewayResult(tuple(argv), code, stdout, "")

    return run


def test_the_stdout_envelope_is_read_when_the_file_has_no_error_envelope(
    sc: Scenario, paths: state.StatePaths
) -> None:
    file_doc = done_result()
    file_doc.update(run=None, phase=None, outcome=None, end_reason=None, exit_code=None)
    stdout = json.dumps(envelope_for(11, agent_id=AGENT, hook="the-hook"))
    run = _run_returning(11, stdout, file_doc)
    with pytest.raises(LaunchError) as caught:
        session.launch(make_launch(), spawn_for(sc, run=run), paths)
    err = caught.value
    assert (err.code, err.no_run, err.agent_id) == ("vetoed", True, AGENT)
    assert err.details["hook"] == "the-hook"


def test_a_headless_launch_reports_the_forwarded_signal(
    sc: Scenario, paths: state.StatePaths
) -> None:
    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        return gateway.GatewayResult(tuple(argv), 0, "", "", forwarded_signal=signal.SIGTERM)

    got = session.launch(make_launch(), spawn_for(sc, run=run), paths)
    assert got.forwarded_signal == signal.SIGTERM


def test_a_directory_put_in_the_placeholders_place_is_removed(paths: state.StatePaths) -> None:
    with session.result_path(paths, DRAFT) as path:
        os.unlink(path)
        os.mkdir(path)
    assert not os.path.lexists(path)


def test_launch_passes_the_decision_flag_only_when_ids_were_given() -> None:
    assert "decision_ids" in {f.name for f in fields(Launch)}
    argv = session.build_argv(make_launch(), result_file=Path("/r/f"))
    assert "--decision-id" not in argv


def test_an_escalation_message_names_where_the_owner_can_be_found(
    sc: Scenario, paths: state.StatePaths
) -> None:
    add_error(sc, 13, agent_id=AGENT, hook="pre-launch")
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert f"agent-spawn show {AGENT}" in caught.value.message


FORGED = json.dumps({"error": {"code": "failed", "message": "m", "agent_id": "ag-x; rm"}})


def test_an_envelope_with_a_forged_agent_id_names_no_agent(
    sc: Scenario, paths: state.StatePaths
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=12,
           stdout=FORGED)  # fmt: skip
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    assert caught.value.agent_id is None


@pytest.mark.parametrize("exit_code", [11, 12, 13])
def test_a_result_object_that_ended_in_the_launch_phase_is_a_failed_launch(
    sc: Scenario, paths: state.StatePaths, exit_code: int
) -> None:
    outcome = {11: "vetoed", 12: "not-started", 13: "escalated"}[exit_code]
    doc = done_result(outcome)
    add_launch(sc, doc, exit=exit_code)
    with pytest.raises(LaunchError) as caught:
        run_headless(sc, paths)
    code = {11: "vetoed", 12: "lower_failed", 13: "escalated"}[exit_code]
    assert (caught.value.code, caught.value.no_run, caught.value.agent_id) == (code, True, AGENT)


def test_a_missing_agent_spawn_is_tool_missing_before_any_state(
    paths: state.StatePaths, sc: Scenario
) -> None:
    gone = AgentSpawn(env=sc.env(), program="/nonexistent/agent-spawn")
    with pytest.raises(LaunchError) as caught:
        session.launch(make_launch(), gone, paths)
    assert (caught.value.code, caught.value.exit_code, caught.value.no_run) == (
        "tool_missing",
        12,
        True,
    )


def test_a_launcher_killed_by_a_signal_is_not_a_pre_run_error(
    sc: Scenario, paths: state.StatePaths
) -> None:
    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        return gateway.GatewayResult(tuple(argv), -9, "", "")

    with pytest.raises(LaunchError) as caught:
        session.launch(make_launch(), spawn_for(sc, run=run), paths)
    assert (caught.value.code, caught.value.exit_code, caught.value.no_run) == (
        "lower_failed",
        12,
        False,
    )
    assert "signal 9" in caught.value.message
    assert list(paths.subdir("results").iterdir()) == []


def test_a_launch_that_outlives_its_bound_is_an_orphan_error(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        seen.update(kw)
        return gateway.GatewayResult(tuple(argv), None, "", "", timed_out=True)

    with pytest.raises(LaunchError) as caught:
        session.launch(make_launch(timeout_s=60), spawn_for(sc, run=run), paths)
    assert caught.value.no_run is False
    assert seen["timeout"] == 60 + session.WAIT_GRACE
    assert seen["forward_signals"] == (signal.SIGTERM, signal.SIGHUP)
    assert seen["ignore_signals"] == (signal.SIGINT,)


def test_the_bound_without_a_configured_timeout_is_the_default(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        seen.update(kw)
        return gateway.GatewayResult(tuple(argv), None, "", "", timed_out=True)

    with pytest.raises(LaunchError):
        session.launch(make_launch(), spawn_for(sc, run=run), paths)
    assert seen["timeout"] == session.HEADLESS_DEFAULT_BOUND + session.WAIT_GRACE


def test_the_environment_passed_is_exactly_the_spawn_environment(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        seen.update(kw)
        return gateway.run(argv, **kw)

    add_launch(sc, done_result())
    session.launch(make_launch(), spawn_for(sc, run=run), paths)
    assert seen["env"] == sc.env()


# --- interactive launches ----


class FakeProc:
    """A stand-in for ``gateway.InteractiveProcess`` that ends after ``polls`` waits."""

    def __init__(self, code: int, polls: int = 2, stubborn: bool = False) -> None:
        self.returncode: int | None = None
        self.code, self.polls, self.stubborn = code, polls, stubborn
        self.sent: list[int] = []
        self.closed = False

    def send_signal(self, sig: int) -> bool:
        self.sent.append(sig)
        return True

    def wait(self, timeout: float) -> bool:
        self.polls -= 1
        if self.polls <= 0 and not (self.stubborn and not self.closed):
            self.returncode = self.code
            return True
        return False

    def close(self) -> None:
        self.closed = True
        if self.returncode is None:
            self.returncode = -9


@pytest.fixture
def pty_tty() -> Any:
    master, slave = os.openpty()
    tty = Tty(slave)
    try:
        yield tty
    finally:
        tty.close()
        os.close(master)


def starter(proc: FakeProc, record: dict[str, Any]) -> Any:
    def start(argv: list[str], **kw: Any) -> FakeProc:
        record.update(argv=argv, **kw)
        return proc

    return start


def test_an_interactive_launch_without_a_terminal_exits_2_no_terminal(
    sc: Scenario, paths: state.StatePaths
) -> None:
    """V-7: ``--placement here`` needs a terminal; nothing is started."""
    with pytest.raises(CliError) as caught:
        session.launch(make_launch(mode="interactive", actor="human:me"), spawn_for(sc), paths)
    assert (caught.value.exit_code, caught.value.reason) == (2, "no_terminal")
    assert sc.calls("agent-spawn") == []
    assert list(paths.subdir("results").iterdir()) == []


def test_an_interactive_launch_runs_on_the_terminal_and_reads_the_file(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty
) -> None:
    record: dict[str, Any] = {}
    proc = FakeProc(0)

    def start(argv: list[str], **kw: Any) -> FakeProc:
        record.update(argv=argv, **kw)
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        return proc

    got = session.launch(
        make_launch(mode="interactive", actor="human:me"),
        spawn_for(sc),
        paths,
        tty=pty_tty,
        start=start,
    )
    assert (got.source, got.run.outcome, got.exit_code) == ("result_file", "done", 0)
    assert record["tty_fd"] == pty_tty.fd and record["env"] == sc.env()
    assert record["argv"][0] == sc.program("agent-spawn")
    assert (
        "--wait" not in record["argv"]
        and record["argv"][record["argv"].index("--placement") + 1] == "here"
    )
    assert proc.closed and "--cwd" not in record["argv"]


def test_an_interactive_exit_14_without_a_file_uses_show(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty
) -> None:
    sc.add("agent-spawn", match=["list"], stdout_json={"agents": [draft_agent()]},
           schema="agent-spawn/cli/list.json")  # fmt: skip
    add_show(sc, done_result("exited-unreported")["run"])
    got = session.launch(
        make_launch(mode="interactive", actor="human:me"),
        spawn_for(sc),
        paths,
        tty=pty_tty,
        start=starter(FakeProc(14), {}),
    )
    assert (got.source, got.run.outcome, got.exit_code) == ("show", "exited-unreported", 14)


def test_sigint_is_ignored_and_sigterm_and_sighup_are_forwarded_while_it_runs(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty
) -> None:
    proc = FakeProc(0, polls=4)
    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}

    def start(argv: list[str], **kw: Any) -> FakeProc:
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        signal.raise_signal(signal.SIGINT)  # ignored
        signal.raise_signal(signal.SIGTERM)  # forwarded
        signal.raise_signal(signal.SIGHUP)  # forwarded
        return proc

    got = session.launch(
        make_launch(mode="interactive", actor="human:me"),
        spawn_for(sc),
        paths,
        tty=pty_tty,
        start=start,
    )
    assert proc.sent == [signal.SIGTERM, signal.SIGHUP]
    assert got.forwarded_signal == signal.SIGTERM
    assert {s: signal.getsignal(s) for s in before} == before


def test_an_interactive_launch_past_its_bound_ends_the_group(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "WAIT_GRACE", 0.0)
    proc = FakeProc(0, stubborn=True)
    with pytest.raises(LaunchError) as caught:
        session.launch(
            make_launch(mode="interactive", actor="human:me", timeout_s=0.001),
            spawn_for(sc),
            paths,
            tty=pty_tty,
            start=starter(proc, {}),
            grace=0.2,
        )
    assert caught.value.no_run is False
    assert proc.sent == [signal.SIGTERM] and proc.closed


def test_a_start_failure_is_a_pre_run_error(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty
) -> None:
    def start(argv: list[str], **kw: Any) -> FakeProc:
        raise gateway.InteractiveStartError("agent-spawn: cannot take the terminal")

    with pytest.raises(LaunchError) as caught:
        session.launch(
            make_launch(mode="interactive", actor="human:me"),
            spawn_for(sc),
            paths,
            tty=pty_tty,
            start=start,
        )
    assert (caught.value.code, caught.value.no_run) == ("lower_failed", True)


def test_the_terminal_is_restored_after_a_launch(
    sc: Scenario, paths: state.StatePaths, pty_tty: Tty
) -> None:
    import termios

    before = termios.tcgetattr(pty_tty.fd)

    def start(argv: list[str], **kw: Any) -> FakeProc:
        attrs = termios.tcgetattr(pty_tty.fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON)
        termios.tcsetattr(pty_tty.fd, termios.TCSANOW, attrs)
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        return FakeProc(0)

    session.launch(
        make_launch(mode="interactive", actor="human:me"),
        spawn_for(sc),
        paths,
        tty=pty_tty,
        start=start,
    )
    assert termios.tcgetattr(pty_tty.fd) == before


# --- from the config ----


def test_from_config_takes_every_value_from_the_effective_config(tmp_path: Path) -> None:
    from ticket_create.config import load_config

    home = tmp_path / "h"
    home.mkdir()
    config = load_config(env={"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}).resolve(
        None
    )
    config = replace(config, me_name="Jo Doe", cwd="session-dir", model="m1", timeout_s=30.0,
                     env_allowlist=("A_B",), setting_sources=("user",))  # fmt: skip
    spec = Launch.from_config(
        config, draft_id=DRAFT, mode="interactive", prompt_file=Path("/p/p.md")
    )
    assert spec.actor == "human:Jo_Doe" and spec.skill == "ticket-create:draft-ticket"
    assert spec.profile.name == "permission-profile.json" and spec.plugin_dirs[0].name == "plugin"
    argv = session.build_argv(spec, result_file=Path("/r/f"))
    assert argv[argv.index("--cwd") + 1] == "session-dir" and "A_B" in argv
    headless = Launch.from_config(
        config, draft_id=DRAFT, mode="headless", prompt_file=Path("/p/p.md")
    )
    assert headless.actor == "auto:ticket-create"
    explicit = Launch.from_config(
        config, draft_id=DRAFT, mode="headless", prompt_file=Path("/p/p.md"), actor="auto:cron"
    )
    assert explicit.actor == "auto:cron"


# --- an interactive launch on a real pseudo-terminal ----

CHILD = str(Path(__file__).parent / "pty_child.py")


def pty_launch(pty: Any, sc: Scenario, tmp_path: Path) -> Any:
    env = {
        "TC_FAKE_SCENARIO": str(sc.path),
        "TC_FAKE_PYTHON": sys.executable,
        "TC_PROGRAM": sc.program("agent-spawn"),
    }
    return pty([sys.executable, "-I", CHILD, "tc-launch"], env=env, cols=200)


def test_the_interactive_launch_prints_one_result_line_and_writes_the_file(
    pty: Any, sc: Scenario, tmp_path: Path
) -> None:
    """V-18 (against the fake): agent-spawn has the terminal, prints its line and the file."""
    add_launch(sc, done_result())
    s = pty_launch(pty, sc, tmp_path)
    s.wait_for_line(r"leftover=\d+")
    screen = s.screen
    assert "launched done source=result_file exit=0" in screen
    assert '"agent_id": "ag-abcdefgh"' in screen and screen.count('"outcome": "done"') >= 1
    assert "restored=True fg-after=True" in screen and "leftover=0" in screen
    assert s.wait_exit() == 0
    argv = sc.calls("agent-spawn")[0]["argv"]
    assert "--placement" in argv and "--wait" not in argv


def test_an_interactive_exit_14_is_read_from_the_file_on_the_terminal(
    pty: Any, sc: Scenario, tmp_path: Path
) -> None:
    add_launch(sc, done_result("exited-unreported"), exit=14)
    s = pty_launch(pty, sc, tmp_path)
    s.wait_for_line(r"leftover=\d+")
    assert "launched exited-unreported source=result_file exit=14" in s.screen
    assert s.wait_exit() == 0


def test_a_launch_that_agent_spawn_refuses_leaves_the_terminal_restored(
    pty: Any, sc: Scenario, tmp_path: Path
) -> None:
    add_error(sc, 11, agent_id=AGENT)
    s = pty_launch(pty, sc, tmp_path)
    s.wait_for_line(r"leftover=\d+")
    assert "launch-error vetoed no_run=True" in s.screen
    assert "restored=True fg-after=True" in s.screen
    assert s.wait_exit() == 11


def test_sigterm_during_an_interactive_launch_is_forwarded_and_the_run_is_mapped(
    pty: Any, sc: Scenario, tmp_path: Path
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], delay=20, exit=0, stdout="")
    s = pty_launch(pty, sc, tmp_path)
    s.wait_for("booted")
    deadline = time.monotonic() + 15
    while not sc.calls("agent-spawn") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sc.calls("agent-spawn")
    s.send_signal(signal.SIGTERM)
    s.wait_for_line(r"leftover=\d+")
    # the fake exits 143 on SIGTERM with no output: a launch with no run and no usable result
    assert "launch-error lower_failed no_run=False" in s.screen
    assert "restored=True fg-after=True" in s.screen
    s.wait_exit()


# --- resume (the Continue order) ----


def test_the_resume_argv_passes_every_safety_flag_and_nothing_a_resume_refuses() -> None:
    spec = make_launch(
        input_file=Path("/state/tmp/template.md"), repo="host.example/g/p", model="m1",
        timeout_s=90.0, decision_ids=("dec-1",), actor="auto:bot",
    )  # fmt: skip
    argv = session.build_resume_argv(spec, AGENT, result_file=Path("/state/results/r.json"))
    assert argv[:2] == ["resume", AGENT]
    assert argv[argv.index("--mode") + 1] == "headless"
    for flag in ("--no-implicit-done", "--wait", "--no-promote", "--json", "--decision-id"):
        assert flag in argv
    assert "--placement" not in argv
    assert argv[argv.index("--result-file") + 1] == "/state/results/r.json"
    assert argv.count("--plugin-dir") == 2
    assert argv[argv.index("--model") + 1] == "m1" and argv[argv.index("--timeout") + 1] == "90s"
    for flag in (
        "--repo", "--worktree", "--cwd", "--kind", "--skill", "--label", "--ephemeral",
        "--input-file", "--dry-run", "--wait-timeout", "--yes", "--force",
    ):  # fmt: skip
        assert flag not in argv


def test_the_interactive_resume_argv_places_here_and_has_no_wait_flags() -> None:
    spec = make_launch(mode="interactive", actor="human:me")
    argv = session.build_resume_argv(spec, AGENT, result_file=Path("/state/results/r.json"))
    assert argv[argv.index("--mode") + 1] == "interactive"
    assert argv[argv.index("--placement") + 1] == "here"
    assert "--wait" not in argv and "--no-implicit-done" not in argv


def test_the_resume_check_argv_has_dry_run_and_no_result_file() -> None:
    argv = session.build_resume_argv(make_launch(), AGENT, dry_run=True)
    assert "--dry-run" in argv and "--result-file" not in argv
    with pytest.raises(ValueError):
        session.build_resume_argv(make_launch(), AGENT)
    with pytest.raises(ValueError):
        session.build_resume_argv(make_launch(), "not-an-agent", dry_run=True)


def test_the_resume_check_needs_a_resume_document_and_no_refusal(sc: Scenario) -> None:
    sc.add("agent-spawn", match=["resume", "--dry-run"], stdout_json=dry_plan(resume=True),
           schema=DRY_SCHEMA)  # fmt: skip
    assert session.kind_check_resume(make_launch(), AGENT, spawn_for(sc)).warnings == ()
    sc.add("agent-spawn", match=["resume", "--dry-run"], stdout_json=dry_plan(),
           schema=DRY_SCHEMA)  # fmt: skip
    with pytest.raises(LaunchError) as info:  # a document that is not a resume
        session.kind_check_resume(make_launch(), AGENT, spawn_for(sc))
    assert info.value.no_run
    refused = dry_plan(resume=True, would_refuse="tainted")
    sc.add("agent-spawn", match=["resume", "--dry-run"], stdout_json=refused, schema=DRY_SCHEMA)
    with pytest.raises(LaunchError):
        session.kind_check_resume(make_launch(), AGENT, spawn_for(sc))


def test_show_last_run_carries_the_mode_and_number_and_refuses_a_run_that_is_not_newer(
    sc: Scenario,
) -> None:
    add_show(sc, done_result()["run"])
    got = session.show_last_run(spawn_for(sc), AGENT)
    assert (got.mode, got.number) == ("headless", 1)
    assert session.show_last_run(spawn_for(sc), AGENT, after_run=0).number == 1
    with pytest.raises(LaunchError) as info:
        session.show_last_run(spawn_for(sc), AGENT, after_run=1)
    assert not info.value.no_run  # a run that may exist: never read as this call's result


# --- the repo id length limit (issue #106) ---------------------------------------------------


def test_build_argv_refuses_a_repo_id_over_255_characters() -> None:
    from tests.test_sibling_contracts import make_launch

    ok = "h/" + "a" * 253
    argv = session.build_argv(make_launch(repo=ok), result_file=Path("/r/f.json"))
    assert f"repo={ok}" in argv
    with pytest.raises(ValueError) as e:
        session.build_argv(make_launch(repo=ok + "a"), result_file=Path("/r/f.json"))
    assert "255" in str(e.value) and "aaaa" not in str(e.value)


# --- window placement (#47) ----


def window_launch(**kw: Any) -> Launch:
    kw.setdefault("actor", "human:me")
    return make_launch(mode="interactive", placement="window", **kw)


def test_the_window_argv_places_a_window_waits_and_passes_the_term_placement() -> None:
    argv = session.build_argv(window_launch(term_placement="side"), result_file=Path("/r/f.json"))
    assert argv[:11] == [
        "launch", "--kind", "draft-ticket", "--mode", "interactive", "--placement", "window",
        "--wait", "--term-placement", "side", "--skill",
    ]  # fmt: skip
    for flag in ("--no-implicit-done", "--cwd", "--wait-timeout"):
        assert flag not in argv
    assert argv[argv.index("--actor") + 1] == "human:me"


def test_a_window_without_a_term_placement_passes_none() -> None:
    argv = session.build_argv(window_launch(), result_file=Path("/r/f.json"))
    assert argv[argv.index("--placement") + 1] == "window" and "--wait" in argv
    assert "--term-placement" not in argv


def test_the_default_placement_is_here_and_the_argv_is_unchanged() -> None:
    assert make_launch(mode="interactive").placement == "here"
    argv = session.build_argv(make_launch(mode="interactive"), result_file=Path("/r/f.json"))
    assert argv[argv.index("--placement") + 1] == "here" and "--wait" not in argv


def test_a_headless_argv_never_carries_a_placement() -> None:
    spec = make_launch(placement="window", term_placement="side")
    for argv in (
        session.build_argv(spec, result_file=Path("/r/f.json")),
        session.build_resume_argv(spec, AGENT, result_file=Path("/r/f.json")),
    ):
        assert "--placement" not in argv and "--term-placement" not in argv


@pytest.mark.parametrize(
    "bad",
    ["-x", "--evil", "a b", "a/b", "a\nb", "x" * 65, "", "日本", "a;b", "$(id)", "a=b"],
)
def test_a_term_placement_that_fails_its_grammar_never_reaches_the_argv(bad: str) -> None:
    with pytest.raises(ValueError):
        session.build_argv(window_launch(term_placement=bad), result_file=Path("/r/f.json"))
    with pytest.raises(ValueError):
        session.build_resume_argv(
            window_launch(term_placement=bad), AGENT, result_file=Path("/r/f.json")
        )


@pytest.mark.parametrize("bad", ["tab", "", "Window", "window ", "--wait"])
def test_a_placement_that_is_not_here_or_window_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        session.build_argv(
            make_launch(mode="interactive", placement=bad), result_file=Path("/r/f.json")
        )


def test_a_term_placement_with_the_placement_here_is_refused() -> None:
    spec = make_launch(mode="interactive", term_placement="side")
    with pytest.raises(ValueError):
        session.build_argv(spec, result_file=Path("/r/f.json"))


def test_the_window_kind_check_argv_is_the_dry_run_and_names_the_placement() -> None:
    argv = session.build_argv(window_launch(), dry_run=True)
    assert "--dry-run" in argv and "--result-file" not in argv


def test_a_window_resume_passes_placement_wait_and_the_term_placement() -> None:
    argv = session.build_resume_argv(
        window_launch(term_placement="side"), AGENT, result_file=Path("/state/results/r.json")
    )
    assert argv[argv.index("--mode") + 1] == "interactive"
    assert argv[argv.index("--placement") + 1] == "window"
    assert "--wait" in argv and argv[argv.index("--term-placement") + 1] == "side"
    assert "--no-implicit-done" not in argv
    plain = session.build_resume_argv(
        window_launch(), AGENT, result_file=Path("/state/results/r.json")
    )
    assert "--term-placement" not in plain and "--wait" in plain


def test_a_window_launch_passes_placement_wait_and_the_term_placement(
    sc: Scenario, paths: state.StatePaths
) -> None:
    add_launch(sc, done_result())
    session.launch(window_launch(term_placement="side"), spawn_for(sc), paths)
    argv = sc.calls("agent-spawn")[0]["argv"]
    assert argv[argv.index("--placement") + 1] == "window" and "--wait" in argv
    assert argv[argv.index("--term-placement") + 1] == "side"


def test_a_window_launch_needs_no_terminal_and_reads_the_result_file(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        seen.update(kw)
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        return gateway.GatewayResult(tuple(argv), 0, "", "")

    got = session.launch(window_launch(), spawn_for(sc, run=run), paths)  # no tty
    assert (got.source, got.run.outcome, got.exit_code) == ("result_file", "done", 0)
    assert seen["timeout"] is None  # a human works in the window: no bound without a timeout
    assert set(seen["forward_signals"]) == {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}
    assert not seen["ignore_signals"]
    assert list(paths.subdir("results").iterdir()) == []


def test_a_window_launch_with_a_timeout_is_bounded_by_it_plus_the_grace(
    sc: Scenario, paths: state.StatePaths
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> gateway.GatewayResult:
        seen.update(kw)
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(done_result()))
        return gateway.GatewayResult(tuple(argv), 0, "", "")

    session.launch(window_launch(timeout_s=90.0), spawn_for(sc, run=run), paths)
    assert seen["timeout"] == 90.0 + session.WAIT_GRACE


def test_a_window_launch_never_snapshots_a_terminal_it_was_given(
    sc: Scenario, paths: state.StatePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the terminal session must not open for a window")

    monkeypatch.setattr(session, "terminal_session", boom)
    add_launch(sc, done_result())
    got = session.launch(window_launch(), spawn_for(sc), paths, tty=None)
    assert got.run.outcome == "done"


TERMCTL_FAILURES = [
    (12, "failed", {"lower_code": "tmux_missing"}),
    (12, "failed", {"lower_code": "tmux_too_old"}),
    (12, "failed", {"lower_code": "server_unavailable"}),
    (12, "tool_missing", {}),
    (2, "usage", {"lower_code": "not_supported"}),
]
LOWER_TEXT = "SECRET-lower-text <b>install tmux with sudo apt</b>"


def _printed(exit_code: int, doc: dict[str, Any]) -> dict[str, Any]:
    """The fake's arguments for an error envelope. agent-spawn's interface prints one at exit 2
    too, but the fake takes a schema-checked envelope only at the exits of its own table, so the
    exit-2 case is printed as plain text."""
    if exit_code == 2:
        return {"stdout": json.dumps(doc)}
    return {"stdout_json": doc, "schema": ERROR_SCHEMA}


def _termctl_envelope(code: str, extra: dict[str, Any]) -> dict[str, Any]:
    return envelope(
        code,
        tool="termctl",
        message=LOWER_TEXT,
        lower_error={"code": "x", "message": LOWER_TEXT},
        **extra,
    )


@pytest.mark.parametrize(("exit_code", "code", "extra"), TERMCTL_FAILURES)
def test_a_termctl_failure_in_a_window_is_one_fixed_error_without_lower_text(
    sc: Scenario, paths: state.StatePaths, exit_code: int, code: str, extra: dict[str, Any]
) -> None:
    sc.add(
        "agent-spawn",
        match=["launch"],
        forbid=["--dry-run"],
        exit=exit_code,
        **_printed(exit_code, _termctl_envelope(code, extra)),
    )  # fmt: skip  (no schema at exit 2)
    with pytest.raises(LaunchError) as caught:
        session.launch(window_launch(), spawn_for(sc), paths)
    err = caught.value
    assert (err.code, err.no_run) == ("lower_failed", True)
    assert err.details == {"tool": "termctl"}
    assert "--placement here" in err.message and "--mode headless" in err.message
    assert "SECRET" not in err.message and "SECRET" not in json.dumps(err.details)


@pytest.mark.parametrize(("exit_code", "code", "extra"), TERMCTL_FAILURES)
def test_the_window_resume_check_maps_a_termctl_failure_the_same_way(
    sc: Scenario, exit_code: int, code: str, extra: dict[str, Any]
) -> None:
    sc.add(
        "agent-spawn",
        match=["resume", "--dry-run"],
        exit=exit_code,
        **_printed(exit_code, _termctl_envelope(code, extra)),
    )  # fmt: skip  (no schema at exit 2)
    with pytest.raises(LaunchError) as caught:
        session.kind_check_resume(window_launch(), AGENT, spawn_for(sc))
    assert (caught.value.code, caught.value.details) == ("lower_failed", {"tool": "termctl"})
    assert "SECRET" not in caught.value.message


def test_the_same_failure_without_a_window_is_the_ordinary_lower_failed(
    sc: Scenario, paths: state.StatePaths
) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=12,
           stdout_json=_termctl_envelope("failed", {"lower_code": "tmux_missing"}),
           schema=ERROR_SCHEMA)  # fmt: skip
    with pytest.raises(LaunchError) as caught:
        session.launch(make_launch(), spawn_for(sc), paths)  # headless: no window
    err = caught.value
    assert err.code == "lower_failed" and err.details["tool"] == "agent-spawn"
    assert "lower_error" in err.details


def test_a_termctl_veto_in_a_window_stays_a_veto(sc: Scenario, paths: state.StatePaths) -> None:
    sc.add("agent-spawn", match=["launch"], forbid=["--dry-run"], exit=11,
           stdout_json=envelope("vetoed", hook="pre-launch", agent_id=AGENT),
           schema=ERROR_SCHEMA)  # fmt: skip
    with pytest.raises(LaunchError) as caught:
        session.launch(window_launch(), spawn_for(sc), paths)
    assert caught.value.code == "vetoed"
