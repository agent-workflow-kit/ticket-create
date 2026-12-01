"""``validate``: offline checks, warnings and the output by exit code (issue #6)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from tests.support import Scenario, load_sample
from tests.test_session import dry_plan
from tests.test_siblings import install_fakes, versions
from ticket_create import siblings, validate
from ticket_create.cli import main

SCHEMAS = Path(__file__).parent.parent / "schemas"
GOOD = ("ticketctl 0.42.2\n", "agent-spawn 0.38.3\n")
CLEAN_PROBE = {
    "probe": True,
    "valid": True,
    "warnings": [],
    "sites": [{"site": "main", "account_id": None, "problems": [], "queries": []}],
}


def _registry() -> Registry:
    reg: Registry = Registry()
    for path in sorted(SCHEMAS.rglob("*.json")):
        doc = json.loads(path.read_text())
        reg = reg.with_resource(doc["$id"], Resource.from_contents(doc))
    return reg


def assert_valid(doc: Any) -> None:
    reg = _registry()
    schema = reg.get_or_retrieve("ticket-create/cli/validate.json").value.contents
    Draft202012Validator(schema, registry=reg).validate(doc)


class Setup:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.sc = Scenario(tmp)
        self.config_home = tmp / "cfg"
        self.config_home.mkdir()
        self.bin: Path | None = None

    def tools(
        self,
        ticketctl: str | None = GOOD[0],
        agent_spawn: str | None = GOOD[1],
        probe: dict[str, Any] | str | None = None,
        probe_exit: int = 0,
        kind_plan: dict[str, Any] | None = None,
    ) -> None:
        """Fake siblings; ``probe`` is what ``ticketctl validate --probe`` prints (a clean
        report by default; a string is printed as is, for an unreadable answer)."""
        versions(self.sc, ticketctl, agent_spawn)
        self.sc.add(
            "agent-spawn",
            match=["launch", "--dry-run"],
            stdout_json=dry_plan(**(kind_plan or {})),
            schema="agent-spawn/cli/launch-dry-run.json",
            times=None,
        )
        match = ["validate", "--probe"]
        if isinstance(probe, str):
            self.sc.add("ticketctl", match=match, stdout=probe, times=None, exit=probe_exit)
        else:
            schema = (
                "ticketctl/cli/validate.json" if probe_exit == 0 else "ticketctl/cli/error.json"
            )
            self.sc.add(
                "ticketctl",
                match=match,
                stdout_json=CLEAN_PROBE if probe is None else probe,
                schema=schema,
                exit=probe_exit,
                times=None,
            )
        self.bin = install_fakes(self.tmp, self.sc)

    def config(self, text: str) -> Path:
        path = self.tmp / "config.yaml"
        path.write_text(text)
        return path

    def run(
        self, *argv: str, config: str | None = None, path: str | None = None
    ) -> tuple[int, dict[str, Any], str, str]:
        env = {
            "PATH": path if path is not None else str(self.bin or ""),
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.config_home),
            "SECRET_TOKEN": "hunter2-do-not-print",
        }
        args = ["validate", *argv]
        if config is not None:
            args += ["--config", str(self.config(config))]
        return self.invoke(args, env)

    def invoke(self, args: list[str], env: dict[str, str]) -> tuple[int, dict[str, Any], str, str]:
        import contextlib
        import io

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*args, "--json"], env=env, human_present=lambda: True)
        text = out.getvalue()
        return code, json.loads(text), text, err.getvalue()


@pytest.fixture
def s(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def names(doc: dict[str, Any]) -> list[str]:
    return [c["name"] for c in doc["checks"]]


def codes(doc: dict[str, Any]) -> list[str]:
    return [w["code"] for w in doc["warnings"]]


def profile(tmp: Path, deny: list[Any]) -> str:
    path = tmp / "profile.json"
    path.write_text(json.dumps({"permissions": {"defaultMode": "default", "deny": deny}}))
    return f"permission_profile: {path}\ncredential_env: [TOKEN]\n"


FULL_DENY = ["Bash(ticketctl:*)", "Bash(agent-spawn *)", "Bash(ticket-create)", "mcp__*"]


# --- the happy path ---------------------------------------------------------------


def test_offline_validate_with_both_tools_is_valid(s: Setup) -> None:
    s.tools()
    code, doc, _, err = s.run()
    assert code == 0 and err == ""
    assert_valid(doc)
    assert doc["valid"] is True and doc["probe"] is False
    assert names(doc) == ["config", "siblings", "skill", "templates"]
    assert all(c["ok"] and c["code"] is None for c in doc["checks"])
    assert validate.missing_denies(doc["profile_denies"]) == []


def test_offline_validate_runs_no_version_comparison(s: Setup) -> None:
    s.tools("ticketctl 0.1.0\n", "agent-spawn 0.1.0\n")
    code, doc, _, _ = s.run()
    assert code == 0 and doc["valid"] is True
    assert "versions" not in names(doc)


def test_validate_calls_nothing_but_version(s: Setup) -> None:
    s.tools()
    s.run()
    assert [c["argv"] for c in s.sc.calls()] == [["--version"], ["--version"]]


def test_validate_probe_adds_the_ticketctl_probe_and_the_kind_check_calls(s: Setup) -> None:
    s.tools()
    s.run("--probe")
    calls = [c["argv"] for c in s.sc.calls()]
    assert calls[:3] == [["--version"], ["--version"], ["validate", "--probe", "--json"]]
    assert len(calls) == 4 and calls[3][:1] == ["launch"] and "--dry-run" in calls[3]


def test_a_sibling_probe_receives_no_credentials(s: Setup) -> None:
    s.tools()
    assert s.bin is not None
    seen = s.tmp / "seen-names"
    wrapper = s.bin / "ticketctl"
    inner = s.tmp / "ticketctl-inner"
    wrapper.rename(inner)
    wrapper.write_text(
        f'#!/bin/sh\n/usr/bin/env | /usr/bin/cut -d= -f1 > "{seen}"\nexec "{inner}" "$@"\n'
    )
    wrapper.chmod(0o755)
    code, _, text, err = s.run("--probe")
    assert code == 0
    names_seen = seen.read_text().split()
    assert "SECRET_TOKEN" not in names_seen
    assert "PATH" in names_seen
    assert "hunter2" not in text + err


# --- warnings ---------------------------------------------------------------------


def test_credential_env_empty_warns_with_the_closed_code(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run()
    assert_valid(doc)
    (warning,) = [w for w in doc["warnings"] if w["code"] == "credential_env_empty"]
    assert "credential_env" in warning["message"]


def test_credential_env_set_removes_the_warning(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run(config="credential_env: [TICKETCTL_TOKEN]\n")
    assert "credential_env_empty" not in codes(doc)


def test_a_replaced_profile_without_denies_warns_naming_every_missing_entry(s: Setup) -> None:
    s.tools()
    cfg = profile(s.tmp, [])
    _, doc, _, _ = s.run(config=cfg)
    assert_valid(doc)
    (w,) = [w for w in doc["warnings"] if w["code"] == "profile_missing_deny"]
    for name in ("ticketctl", "agent-spawn", "ticket-create", "mcp__*"):
        assert name in w["message"]


def test_the_message_names_only_the_missing_entries(s: Setup) -> None:
    s.tools()
    cfg = profile(s.tmp, ["Bash(ticketctl:*)", "mcp__*"])
    _, doc, _, _ = s.run(config=cfg)
    (w,) = [w for w in doc["warnings"] if w["code"] == "profile_missing_deny"]
    assert "agent-spawn" in w["message"] and "ticket-create" in w["message"]
    assert "ticketctl" not in w["message"] and "mcp__*" not in w["message"]
    assert doc["profile_denies"] == ["Bash(ticketctl:*)", "mcp__*"]


def test_a_profile_denying_all_four_has_no_warning_and_lists_the_denies(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run(config=profile(s.tmp, FULL_DENY))
    assert "profile_missing_deny" not in codes(doc)
    assert doc["profile_denies"] == FULL_DENY


@pytest.mark.parametrize(
    "rule",
    [
        "Bash(ticketctl-extra:*)",  # another program that starts with the name
        "Bash(xticketctl:*)",
        "Bash(echo ticketctl)",
        "Read(ticketctl)",
        "Bash(ticketctl status)",  # a narrow rule denies one subcommand only
        "Bash(ticketctl status:*)",
        "Bash(ticketctl create *)",
        "Bash(ticketctl:status)",
        "Bash(ticketctl-extra*)",
        "ticketctl",  # not a Bash rule
        "mcp__server",  # not the wildcard
        "Bash",
        "",
    ],
)
def test_rules_that_do_not_cover_ticketctl_do_not_count(s: Setup, rule: str) -> None:
    s.tools()
    rest = ["Bash(agent-spawn:*)", "Bash(ticket-create:*)", "mcp__*"]
    _, doc, _, _ = s.run(config=profile(s.tmp, [rule, *rest]))
    (w,) = [w for w in doc["warnings"] if w["code"] == "profile_missing_deny"]
    assert "ticketctl" in w["message"]


@pytest.mark.parametrize(
    "rule", ["Bash(ticketctl)", "Bash(ticketctl:*)", "Bash(ticketctl *)", "Bash(ticketctl*)"]
)
def test_bash_deny_forms_that_start_with_the_name_count(s: Setup, rule: str) -> None:
    s.tools()
    rest = ["Bash(agent-spawn:*)", "Bash(ticket-create:*)", "mcp__*"]
    _, doc, _, _ = s.run(config=profile(s.tmp, [rule, *rest]))
    assert "profile_missing_deny" not in codes(doc)


def test_no_profile_warning_when_the_bundled_profile_is_used(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run()
    assert "profile_missing_deny" not in codes(doc)


def test_the_bundled_profile_denies_are_listed_when_none_is_replaced(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run()
    assert_valid(doc)
    assert validate.missing_denies(doc["profile_denies"]) == []
    assert "mcp__*" in doc["profile_denies"]
    assert "Bash(ticketctl:*)" in doc["profile_denies"]


def test_a_missing_bundled_profile_warns_instead_of_listing(
    s: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import resolve

    s.tools()
    monkeypatch.setattr(resolve, "bundled_plugin_dir", lambda: None)
    _, doc, _, _ = s.run()
    assert doc["profile_denies"] == []
    assert "profile_missing_deny" in codes(doc)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        '{"permissions": []}',
        '{"permissions": {"deny": "mcp__*"}}',
        "﻿{}",
        # duplicate object keys: the claude-session loader refuses them, so no denies are trusted
        '{"permissions": {"deny": [], "deny": ["Bash(ticketctl:*)", "mcp__*"]}}',
        '{"permissions": {"deny": ["mcp__*"]}, "permissions": {"deny": []}}',
        # non-finite constants
        '{"permissions": {"deny": ["mcp__*"], "x": NaN}}',
        '{"permissions": {"deny": ["mcp__*"], "x": Infinity}}',
        '{"permissions": {"deny": ["mcp__*"], "x": -Infinity}}',
    ],
)
def test_an_unusable_profile_counts_as_having_no_denies(s: Setup, content: str) -> None:
    s.tools()
    path = s.tmp / "p.json"
    path.write_text(content)
    code, doc, _, _ = s.run(config=f"permission_profile: {path}\ncredential_env: [T]\n")
    assert code == 0
    assert_valid(doc)
    (w,) = [w for w in doc["warnings"] if w["code"] == "profile_missing_deny"]
    assert "ticketctl" in w["message"] and doc["profile_denies"] == []


def test_an_invalid_or_oversized_bundled_profile_warns_and_lists_no_denies(
    s: Setup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ticket_create import resolve

    s.tools()
    bad = tmp_path / "bundled-profile.json"
    for content in ("not json", " " * (validate.PROFILE_CAP + 1)):
        bad.write_text(content)
        monkeypatch.setattr(resolve, "bundled_profile_path", lambda: bad)
        code, doc, _, _ = s.run()
        assert code == 0
        assert doc["profile_denies"] == []
        (w,) = [w for w in doc["warnings"] if w["code"] == "profile_missing_deny"]
        assert "ticketctl" in w["message"]


def test_a_missing_profile_file_is_a_warning_not_a_crash(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(
        config=f"permission_profile: {s.tmp / 'nope.json'}\ncredential_env: [T]\n"
    )
    assert code == 0 and "profile_missing_deny" in codes(doc)


def test_profile_denies_are_capped_and_non_strings_ignored(s: Setup) -> None:
    s.tools()
    deny = ["x" * 400, 5, None, *[f"Bash(t{i})" for i in range(300)]]
    _, doc, _, _ = s.run(config=profile(s.tmp, deny))
    assert_valid(doc)
    assert len(doc["profile_denies"]) == 200
    assert all(len(d) <= 256 for d in doc["profile_denies"])


def test_a_symlinked_profile_is_read(s: Setup) -> None:
    s.tools()
    real = s.tmp / "dotfiles"
    real.mkdir()
    (real / "profile.json").write_text(json.dumps({"permissions": {"deny": FULL_DENY}}))
    link = s.tmp / "link.json"
    link.symlink_to(real / "profile.json")
    _, doc, _, _ = s.run(config=f"permission_profile: {link}\ncredential_env: [T]\n")
    assert "profile_missing_deny" not in codes(doc)
    assert doc["profile_denies"] == FULL_DENY


def test_a_fifo_profile_is_unreadable_and_does_not_hang(tmp_path: Path) -> None:
    fifo = tmp_path / "profile.fifo"
    os.mkfifo(fifo)
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(validate.read_denies(str(fifo))), daemon=True
    )
    worker.start()
    worker.join(timeout=3)
    hung = worker.is_alive()
    if hung:  # unblock the reader so the thread ends
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        worker.join(timeout=3)
    assert not hung, "read_denies blocked on a FIFO"
    assert result == [([], "the file cannot be read or is not JSON")]


def test_a_long_control_character_deny_still_fits_the_schema(s: Setup) -> None:
    s.tools()
    _, doc, _, _ = s.run(config=profile(s.tmp, ["\x1b" * 200, *FULL_DENY]))
    assert_valid(doc)
    assert all(len(d) <= 256 for d in doc["profile_denies"])


def test_profile_text_is_sanitized(s: Setup) -> None:
    s.tools()
    _, doc, text, _ = s.run(config=profile(s.tmp, ["Bash(a\x1b[31m)"]))
    assert "\x1b" not in text and "\\u001b" not in text
    assert_valid(doc)


# --- siblings: exit 12 ---------------------------------------------------------------


def test_a_missing_sibling_exits_12_and_still_prints_the_document(s: Setup) -> None:
    versions(s.sc, *GOOD)
    s.bin = install_fakes(s.tmp, s.sc, tools=("ticketctl",))
    code, doc, _, _ = s.run()
    assert code == 12
    assert_valid(doc)
    assert doc["valid"] is False
    assert doc["error"]["code"] == "tool_missing"
    assert doc["error"]["details"] == {
        "tool": "agent-spawn",
        "install": siblings.SIBLING_BY_TOOL["agent-spawn"].install,
    }
    check = {c["name"]: c for c in doc["checks"]}
    assert check["config"]["ok"] is True
    assert check["siblings"] == {"name": "siblings", "ok": False, "code": "tool_missing"}


def test_an_empty_path_misses_both(s: Setup) -> None:
    code, doc, _, _ = s.run(path="")
    assert code == 12 and doc["error"]["code"] == "tool_missing"
    assert doc["error"]["details"]["tool"] == "ticketctl"
    assert "agent-spawn" in doc["error"]["message"]


def test_too_old_is_data_without_probe_and_exit_12_with_it(s: Setup) -> None:
    s.tools("ticketctl 0.1.0\n", "agent-spawn 0.38.3\n")
    code, doc, _, _ = s.run()
    assert code == 0 and doc["valid"] is True
    code, doc, _, _ = s.run("--probe")
    assert code == 12
    assert_valid(doc)
    err = doc["error"]
    spec = siblings.SIBLING_BY_TOOL["ticketctl"]
    assert err["code"] == "tool_too_old"
    assert err["details"] == {
        "tool": "ticketctl",
        "minimum": spec.minimum,
        "found": "0.1.0",
        "install": spec.install,
    }
    versions_check = {c["name"]: c for c in doc["checks"]}["versions"]
    assert versions_check == {"name": "versions", "ok": False, "code": "tool_too_old"}
    assert doc["valid"] is False and doc["probe"] is True


def test_unreadable_version_is_exit_12_lower_failed_with_probe(s: Setup) -> None:
    s.tools("garbage\n", GOOD[1])
    code, doc, _, _ = s.run("--probe")
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert {c["name"]: c for c in doc["checks"]}["versions"]["code"] == "lower_failed"
    assert "garbage" not in doc["error"]["message"]
    assert_valid(doc)


def test_version_zero_zero_zero_is_a_warning_with_probe(s: Setup) -> None:
    s.tools(GOOD[0], "agent-spawn 0.0.0\n")
    code, doc, _, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is True
    assert "version_unreadable" in codes(doc)
    assert_valid(doc)


def probe_calls(s: Setup) -> list[list[str]]:
    return [c["argv"] for c in s.sc.calls("ticketctl") if c["argv"][:1] == ["validate"]]


def test_probe_runs_ticketctl_validate_and_the_kind_check(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is True
    assert names(doc) == [
        "config", "siblings", "skill", "templates", "ticketctl", "versions", "kind_check",
    ]  # fmt: skip
    by = {c["name"]: c for c in doc["checks"]}
    assert by["ticketctl"] == {"name": "ticketctl", "ok": True, "code": None}
    assert by["kind_check"] == {"name": "kind_check", "ok": True, "code": None}
    dry = [c["argv"] for c in s.sc.calls("agent-spawn") if "--dry-run" in c["argv"]]
    assert len(dry) == 1 and "--result-file" not in dry[0] and "--mode" in dry[0]
    assert probe_calls(s) == [["validate", "--probe", "--json"]]
    assert_valid(doc)


def test_a_failed_kind_check_is_data_with_the_lower_code(s: Setup) -> None:
    s.tools(kind_plan={"kind": "draft-tickets"})
    code, doc, _, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is False
    assert check_of(doc, "kind_check") == {
        "name": "kind_check",
        "ok": False,
        "code": "lower_failed",
    }
    assert_valid(doc)


def test_inherited_mcp_in_the_kind_check_is_the_warning_mcp_inherited(s: Setup) -> None:
    s.tools(kind_plan={"plan_profile": {"mcp": "inherit", "fallback": False}})
    code, doc, _, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is True and "mcp_inherited" in codes(doc)
    assert_valid(doc)


def test_the_kind_check_leaves_no_prompt_file_behind(s: Setup) -> None:
    s.tools()
    s.run("--probe")
    assert [p for p in s.tmp.rglob("*.md") if "prompts" in p.parts] == []


def test_offline_validate_never_runs_the_ticketctl_probe(s: Setup) -> None:
    s.tools()
    s.run()
    assert probe_calls(s) == []


def test_probe_passes_ticketctls_config_and_site(s: Setup) -> None:
    s.tools()
    cfg = s.tmp / "tc.yaml"
    s.run("--probe", config=f"ticketctl:\n  config: {cfg}\n  site: main\n")
    assert probe_calls(s) == [["validate", "--probe", "--json", f"--config={cfg}", "--site=main"]]


def check_of(doc: dict[str, Any], name: str) -> dict[str, Any]:
    return next(c for c in doc["checks"] if c["name"] == name)


def test_probe_problems_are_data_with_exit_0(s: Setup) -> None:
    s.tools(probe=load_sample("ticketctl", "validate-probe"))
    code, doc, _, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is False  # a failed check makes valid false
    assert check_of(doc, "ticketctl") == {
        "name": "ticketctl",
        "ok": False,
        "code": "probe_problems",
    }
    assert_valid(doc)


def test_a_failed_probe_call_is_data_with_the_lower_code(s: Setup) -> None:
    error = {
        "error": {
            "code": "auth_required",
            "message": "token variable unset",
            "reason": None,
            "retryable": False,
            "retry_after_s": None,
            "outcome_unknown": False,
            "site": "main",
            "key": None,
            "details": None,
        }
    }
    s.tools(probe=error, probe_exit=12)
    code, doc, text, _ = s.run("--probe")
    assert code == 0 and doc["valid"] is False
    assert check_of(doc, "ticketctl") == {"name": "ticketctl", "ok": False, "code": "auth_required"}
    assert "token variable unset" not in text
    assert_valid(doc)


def test_an_unusable_probe_answer_is_data_too(s: Setup) -> None:
    s.tools(probe="not json")
    code, doc, _, _ = s.run("--probe")
    assert code == 0
    assert check_of(doc, "ticketctl") == {"name": "ticketctl", "ok": False, "code": "lower_failed"}
    assert_valid(doc)


def test_a_ticketctl_config_path_the_client_refuses_is_a_failed_check_not_a_crash() -> None:
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        credential_env=(), ticketctl_config=Path("/a\nb.yaml"), ticketctl_site=None
    )
    ctx = SimpleNamespace(env={"PATH": ""})
    got = validate._ticketctl_check(ctx, cfg)  # type: ignore[arg-type]
    assert got["name"] == "ticketctl" and got["ok"] is False


def test_a_missing_sibling_skips_the_ticketctl_probe(s: Setup) -> None:
    versions(s.sc, *GOOD)
    s.sc.add(
        "ticketctl",
        match=["validate", "--probe"],
        stdout_json=CLEAN_PROBE,
        schema="ticketctl/cli/validate.json",
        times=None,
    )
    s.bin = install_fakes(s.tmp, s.sc, tools=("ticketctl",))  # no agent-spawn on PATH
    code, doc, _, _ = s.run("--probe")
    assert code == 12
    assert check_of(doc, "ticketctl").get("skipped") is True
    assert probe_calls(s) == []


# --- skill and templates (#20) ----------------------------------------------------------


def make_plugin(root: Path, name: str, skill: str) -> Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))
    (root / "skills" / skill).mkdir(parents=True)
    (root / "skills" / skill / "SKILL.md").write_text("x")
    return root


def checks_of(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in doc["checks"]}


def test_the_default_skill_is_found_in_the_bundled_plugin(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run()
    assert code == 0 and doc["valid"] is True
    assert checks_of(doc)["skill"] == {"name": "skill", "ok": True, "code": None}
    assert checks_of(doc)["templates"] == {"name": "templates", "ok": True, "code": None}
    assert_valid(doc)


def test_a_skill_in_a_configured_plugin_dir_is_found(s: Setup) -> None:
    s.tools()
    plugin = make_plugin(s.tmp / "acme-dir", "acme", "draft")
    code, doc, _, _ = s.run(
        config=f"skill: acme:draft\nplugin_dirs: [{plugin}]\ncredential_env: [T]\n"
    )
    assert code == 0 and doc["valid"] is True
    assert checks_of(doc)["skill"]["ok"] is True


def test_a_missing_skill_is_data_with_exit_0_and_the_code(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(config="skill: acme:nope\ncredential_env: [T]\n")
    assert code == 0 and doc["valid"] is False
    assert checks_of(doc)["skill"] == {"name": "skill", "ok": False, "code": "skill_not_found"}
    assert_valid(doc)


def test_a_bare_skill_name_warns_and_passes(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(config="skill: draft\ncredential_env: [T]\n")
    assert code == 0 and doc["valid"] is True
    assert checks_of(doc)["skill"]["ok"] is True
    assert "skill_unchecked" in codes(doc)
    assert_valid(doc)


def test_a_bad_template_is_data_with_the_code(s: Setup) -> None:
    s.tools()
    good = s.tmp / "good.md"
    good.write_text("x")
    bad = s.tmp / "bad name.md"
    bad.write_text("x")
    code, doc, _, _ = s.run(
        config=f"templates:\n  Bug: {good}\n  Task: {json.dumps(str(bad))}\ncredential_env: [T]\n"
    )
    assert code == 0 and doc["valid"] is False
    assert checks_of(doc)["templates"] == {
        "name": "templates", "ok": False, "code": "template_invalid",
    }  # fmt: skip
    assert checks_of(doc)["skill"]["ok"] is True
    assert_valid(doc)


def test_a_missing_template_file_fails_the_templates_check(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(
        config=f"templates:\n  default: {s.tmp / 'gone.md'}\ncredential_env: [T]\n"
    )
    assert code == 0 and checks_of(doc)["templates"]["ok"] is False


def test_skill_and_template_checks_read_no_template_content(s: Setup) -> None:
    s.tools()
    big = s.tmp / "big.md"
    big.write_bytes(b"\xff" * 600_000)
    code, doc, _, _ = s.run(config=f"templates:\n  default: {big}\ncredential_env: [T]\n")
    assert code == 0 and checks_of(doc)["templates"]["ok"] is True


def test_a_repo_override_with_a_missing_skill_fails_the_skill_check(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(
        config="credential_env: [T]\nrepos:\n  example.com/a/b:\n    skill: acme:nope\n"
    )
    assert code == 0 and doc["valid"] is False
    assert checks_of(doc)["skill"] == {"name": "skill", "ok": False, "code": "skill_not_found"}
    assert_valid(doc)


def test_a_repo_override_plugin_dir_can_supply_the_skill(s: Setup) -> None:
    s.tools()
    plugin = make_plugin(s.tmp / "acme-dir", "acme", "draft")
    code, doc, _, _ = s.run(
        config=f"credential_env: [T]\nrepos:\n  example.com/a/b:\n    skill: acme:draft\n"
        f"    plugin_dirs: [{plugin}]\n"
    )
    assert code == 0 and doc["valid"] is True


def test_a_repo_override_with_a_missing_template_fails_the_templates_check(s: Setup) -> None:
    s.tools()
    gone = s.tmp / "gone.md"
    code, doc, _, _ = s.run(
        config=f"credential_env: [T]\nrepos:\n  example.com/a/b:\n    templates:\n"
        f"      Bug: {gone}\n"
    )
    assert code == 0 and doc["valid"] is False
    assert checks_of(doc)["templates"] == {
        "name": "templates", "ok": False, "code": "template_invalid",
    }  # fmt: skip


def test_text_output_names_the_bad_templates_and_the_searched_directories(
    s: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    s.tools()
    bad = s.tmp / "bad name.md"
    bad.write_text("x")
    gone = s.tmp / "gone.md"
    cfg = s.config(
        f"skill: acme:nope\ncredential_env: [T]\ntemplates:\n  Bug: {gone}\n"
        f"  Task: {json.dumps(str(bad))}\n"
    )
    env = {"PATH": str(s.bin), "HOME": str(s.tmp), "XDG_CONFIG_HOME": str(s.config_home)}
    code = main(["validate", "--config", str(cfg)], env=env, human_present=lambda: True)
    out = capsys.readouterr().out
    assert code == 0
    assert "templates.Bug: missing" in out and "templates.Task: bad_base_name" in out
    assert "skill: failed" in out and "searched" in out


# --- config: exit 2 ----------------------------------------------------------------


def test_invalid_config_exits_2_and_prints_the_document(s: Setup) -> None:
    s.tools()
    code, doc, _, _ = s.run(config="mode: sideways\n")
    assert code == 2
    assert_valid(doc)
    assert doc["valid"] is False and doc["probe"] is False
    assert doc["checks"] == [{"name": "config", "ok": False, "code": "invalid_config"}]
    assert doc["error"]["code"] == "invalid_config"
    assert doc["error"]["details"] == {"config_key": "mode"}
    assert doc["profile_denies"] == [] and doc["warnings"] == []
    assert s.sc.calls() == []


def test_invalid_config_with_probe_keeps_the_probe_flag(s: Setup) -> None:
    _, doc, _, _ = s.run("--probe", config="mode: sideways\n")
    assert doc["probe"] is True


# --- text output ---------------------------------------------------------------------


def test_human_output_lists_checks_and_warnings(
    s: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    s.tools()
    env = {"PATH": str(s.bin), "HOME": str(s.tmp), "XDG_CONFIG_HOME": str(s.config_home)}
    code = main(["validate"], env=env, human_present=lambda: True)
    out = capsys.readouterr().out
    assert code == 0
    assert "config: ok" in out and "siblings: ok" in out
    assert "warning credential_env_empty" in out


# --- unit: deny matching ------------------------------------------------------------


def test_missing_denies_order_is_stable() -> None:
    assert validate.missing_denies([]) == ["ticketctl", "agent-spawn", "ticket-create", "mcp__*"]
    assert validate.missing_denies(FULL_DENY) == []
