"""The sibling check: resolution, version parsing and the errors it maps to (issue #6).

The fakes run through small wrapper scripts in a private ``bin`` directory (the fake binaries
find their scenario through two variables the gateway's explicit environment does not carry),
and every call names that directory as its ``PATH``: no test reaches the ambient ``PATH``.
"""

from __future__ import annotations

import re
import stat
from pathlib import Path

import pytest

from tests.support import FAKEBIN, Scenario
from ticket_create import gateway, siblings
from ticket_create.errors import CliError

INTERFACE = Path(__file__).parent.parent / "docs" / "interface.md"


def install_fakes(tmp: Path, sc: Scenario, tools: tuple[str, ...] = siblings.TOOLS) -> Path:
    """A directory holding one wrapper per tool; returns it (use it as ``PATH``)."""
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    env = sc.env()
    for tool in tools:
        script = bindir / tool
        script.write_text(
            "#!/bin/sh\n"
            f"export TC_FAKE_SCENARIO='{env['TC_FAKE_SCENARIO']}'\n"
            f"export TC_FAKE_PYTHON='{env['TC_FAKE_PYTHON']}'\n"
            f'exec "{FAKEBIN / tool}" "$@"\n'
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bindir


def versions(sc: Scenario, ticketctl: str | None, agent_spawn: str | None, **kw: object) -> None:
    for tool, text in (("ticketctl", ticketctl), ("agent-spawn", agent_spawn)):
        if text is not None:
            sc.add(tool, match=["--version"], stdout=text, times=None, **kw)  # type: ignore[arg-type]


@pytest.fixture
def sc(tmp_path: Path) -> Scenario:
    return Scenario(tmp_path)


def by_tool(checks: list[siblings.SiblingCheck]) -> dict[str, siblings.SiblingCheck]:
    return {c.tool: c for c in checks}


# --- version parsing ------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "triple", "pre"),
    [
        ("0.30.0", (0, 30, 0), False),
        ("ticketctl 0.42.2\n", (0, 42, 2), False),
        ("  agent-spawn 0.38.3  ", (0, 38, 3), False),
        ("1.2.3+build.5", (1, 2, 3), False),
        ("1.2.3rc1", (1, 2, 3), True),
        ("1.2.3-rc.1", (1, 2, 3), True),
        ("1.2.3.dev4", (1, 2, 3), True),
        ("1.2.3a1", (1, 2, 3), True),
        ("1.2.3.post1", (1, 2, 3), False),
        ("1.2.3.post1.dev2", (1, 2, 3), True),
        ("999999999.0.0", (999999999, 0, 0), False),
    ],
)
def test_parse_version_accepts_strict_forms(
    text: str, triple: tuple[int, int, int], pre: bool
) -> None:
    parsed = siblings.parse_version(text)
    assert parsed is not None
    assert ((parsed.major, parsed.minor, parsed.patch), parsed.prerelease) == (triple, pre)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "\n",
        "1.2",
        "1",
        "1.2.3.4",
        "v1.2.3",
        "01.2.3",
        "1.02.3",
        "1.2.-3",
        "-1.2.3",
        "1.2.x",
        "1000000000.0.0",
        "99999999999999999999999.0.0",
        "１.２.３",  # full-width digits
        "1.2.3\n4.5.6",
        "ticketctl",
        "ticketctl 1.2.3 extra",
        "1.2.3 \x1b[31m",
        "1.2.3;rm",
        "1.2.3" + "a" * 500,
        "9" * 100_000,
        "1.2.3\x00",
    ],
)
def test_parse_version_refuses_everything_else(text: str) -> None:
    assert siblings.parse_version(text) is None


def test_parse_version_names_the_tool_it_expects() -> None:
    assert siblings.parse_version("ticketctl 1.2.3", tool="agent-spawn") is None
    assert siblings.parse_version("agent-spawn 1.2.3", tool="agent-spawn") is not None
    assert siblings.parse_version("1.2.3", tool="agent-spawn") is not None


def test_a_prerelease_sorts_below_its_release_and_above_the_one_before() -> None:
    pre = siblings.parse_version("0.30.0rc1")
    rel = siblings.parse_version("0.30.0")
    older = siblings.parse_version("0.29.9")
    assert pre and rel and older
    assert older < pre < rel
    assert not rel < rel


# --- the pinned table ------------------------------------------------------------


def _interface_row(tool: str) -> str:
    for line in INTERFACE.read_text().splitlines():
        if line.startswith(f"| {tool} |"):
            return line
    raise AssertionError(f"no Dependencies row for {tool}")


@pytest.mark.parametrize("sibling", siblings.SIBLINGS, ids=lambda s: s.tool)
def test_the_table_matches_the_interface(sibling: siblings.Sibling) -> None:
    row = _interface_row(sibling.tool)
    assert f"`{sibling.minimum}`" in row
    assert f"`{sibling.install}`" in row


def test_the_minimums_parse_and_the_install_commands_name_no_organization_but_the_kit() -> None:
    for sibling in siblings.SIBLINGS:
        assert siblings.parse_version(sibling.minimum) is not None
        assert re.fullmatch(
            rf"uv tool install git\+https://github\.com/agent-workflow-kit/{sibling.tool}",
            sibling.install,
        )


# --- the check -------------------------------------------------------------------


def test_both_siblings_ok(tmp_path: Path, sc: Scenario) -> None:
    versions(sc, "ticketctl 0.42.2\n", "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc)
    got = siblings.check_siblings({"PATH": str(bindir)}, versions=True)
    assert [c.tool for c in got] == ["ticketctl", "agent-spawn"]
    assert all(c.status == "ok" for c in got)
    assert by_tool(got)["ticketctl"].found == "0.42.2"
    assert siblings.first_error(got) is None


def test_only_the_version_probe_is_run(tmp_path: Path, sc: Scenario) -> None:
    versions(sc, "ticketctl 0.42.2\n", "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc)
    siblings.check_siblings({"PATH": str(bindir)}, versions=True)
    assert [c["argv"] for c in sc.calls()] == [["--version"], ["--version"]]


def test_a_missing_tool_is_missing_with_its_install_command(tmp_path: Path, sc: Scenario) -> None:
    versions(sc, "ticketctl 0.42.2\n", "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc, tools=("ticketctl",))
    got = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True))
    assert got["ticketctl"].status == "ok"
    assert got["agent-spawn"].status == "missing"
    assert got["agent-spawn"].install == siblings.SIBLING_BY_TOOL["agent-spawn"].install


@pytest.mark.parametrize("env", [{}, {"PATH": ""}, {"PATH": "relative/dir:."}])
def test_no_usable_path_means_both_missing(env: dict[str, str]) -> None:
    got = siblings.check_siblings(env, versions=True)
    assert [c.status for c in got] == ["missing", "missing"]


def test_an_old_tool_is_too_old_only_when_versions_are_checked(
    tmp_path: Path, sc: Scenario
) -> None:
    versions(sc, "ticketctl 0.29.0\n", "agent-spawn 0.33.9\n")
    bindir = install_fakes(tmp_path, sc)
    got = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True))
    assert got["ticketctl"].status == "too_old" and got["ticketctl"].found == "0.29.0"
    assert got["agent-spawn"].status == "too_old"
    plain = siblings.check_siblings({"PATH": str(bindir)}, versions=False)
    assert [c.status for c in plain] == ["present", "present"]
    assert [c.found for c in plain] == [None, None]


def test_the_exact_minimum_passes_and_a_prerelease_of_it_does_not(
    tmp_path: Path, sc: Scenario
) -> None:
    minimum = siblings.SIBLING_BY_TOOL["ticketctl"].minimum
    spawn_minimum = siblings.SIBLING_BY_TOOL["agent-spawn"].minimum
    versions(sc, f"ticketctl {minimum}\n", f"agent-spawn {spawn_minimum}rc1\n")
    bindir = install_fakes(tmp_path, sc)
    got = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True))
    assert got["ticketctl"].status == "ok"
    assert got["agent-spawn"].status == "too_old"  # the prerelease of its own minimum


def test_a_post_release_of_the_minimum_passes(tmp_path: Path, sc: Scenario) -> None:
    spawn_minimum = siblings.SIBLING_BY_TOOL["agent-spawn"].minimum
    versions(sc, "ticketctl 0.30.0.post1\n", f"agent-spawn {spawn_minimum}.post1\n")
    bindir = install_fakes(tmp_path, sc)
    got = siblings.check_siblings({"PATH": str(bindir)}, versions=True)
    assert [c.status for c in got] == ["ok", "ok"]


def test_a_prerelease_of_a_newer_version_passes(tmp_path: Path, sc: Scenario) -> None:
    versions(sc, "ticketctl 9.0.0rc1\n", "agent-spawn 9.0.0-rc.1\n")
    bindir = install_fakes(tmp_path, sc)
    got = siblings.check_siblings({"PATH": str(bindir)}, versions=True)
    assert [c.status for c in got] == ["ok", "ok"]


@pytest.mark.parametrize("garbage", ["zzz-garbage-zzz\n", "\n", "1.2\n", "x" * 100_000 + "\n"])
def test_unparseable_output_is_unreadable_with_a_reason_and_no_echo(
    tmp_path: Path, sc: Scenario, garbage: str
) -> None:
    versions(sc, garbage, "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc)
    got = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True))
    check = got["ticketctl"]
    assert check.status == "unreadable" and check.found is None
    assert check.reason and "zzz" not in check.reason


def test_a_failing_version_call_is_unreadable(tmp_path: Path, sc: Scenario) -> None:
    sc.add("ticketctl", match=["--version"], exit=1, stderr="boom", times=None)
    versions(sc, None, "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc)
    check = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True))["ticketctl"]
    assert check.status == "unreadable"
    assert check.reason is not None and "exit 1" in check.reason and "boom" not in check.reason


def test_a_hung_version_call_is_unreadable(tmp_path: Path, sc: Scenario) -> None:
    sc.add("ticketctl", match=["--version"], stdout="ticketctl 0.42.2\n", delay=5.0, times=None)
    versions(sc, None, "agent-spawn 0.38.3\n")
    bindir = install_fakes(tmp_path, sc)
    check = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=True, timeout=0.5))[
        "ticketctl"
    ]
    assert check.status == "unreadable" and check.reason == "timed out"


def test_version_zero_zero_zero_is_unverified_not_too_old(tmp_path: Path, sc: Scenario) -> None:
    versions(sc, "ticketctl 0.42.2\n", "agent-spawn 0.0.0\n")
    bindir = install_fakes(tmp_path, sc)
    got = siblings.check_siblings({"PATH": str(bindir)}, versions=True)
    check = by_tool(got)["agent-spawn"]
    assert check.status == "unverified" and check.found == "0.0.0"
    assert siblings.first_error(got) is None


def test_a_tool_that_is_not_executable_counts_as_missing(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ticketctl").write_text("#!/bin/sh\n")  # no execute bit
    got = by_tool(siblings.check_siblings({"PATH": str(bindir)}, versions=False))
    assert got["ticketctl"].status == "missing"


def test_a_substitute_runner_replaces_the_gateway() -> None:
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []

    def fake(argv, *, env, timeout=None, max_output=0):  # type: ignore[no-untyped-def]
        seen.append((tuple(argv), dict(env)))
        return gateway.GatewayResult(tuple(argv), 0, f"{argv[0]} 9.9.9\n", "")

    got = siblings.check_siblings({"PATH": "/x", "SECRET": "s3"}, versions=True, run=fake)
    assert [c.status for c in got] == ["ok", "ok"]
    assert [a for a, _ in seen] == [("ticketctl", "--version"), ("agent-spawn", "--version")]
    assert all("SECRET" not in e for _, e in seen)
    assert all(e["PATH"] == "/x" for _, e in seen)


def test_child_env_keeps_only_a_short_allowlist() -> None:
    env = {
        "PATH": "/p",
        "HOME": "/h",
        "XDG_CONFIG_HOME": "/c",
        "LANG": "C",
        "TOKEN": "secret",
        "JIRA_API_TOKEN": "secret",
        "TC_FAKE_SCENARIO": "x",
    }
    assert siblings.child_env(env) == {
        "PATH": "/p",
        "HOME": "/h",
        "XDG_CONFIG_HOME": "/c",
        "LANG": "C",
    }


# --- the errors ------------------------------------------------------------------


def _check(status: siblings.Status, found: str | None = None, reason: str | None = None):  # type: ignore[no-untyped-def]
    spec = siblings.SIBLING_BY_TOOL["agent-spawn"]
    return siblings.SiblingCheck(
        spec.tool, spec.minimum, spec.install, status=status, found=found, reason=reason
    )


def test_the_missing_message_covers_a_tool_that_does_not_start() -> None:
    err = siblings.first_error([siblings.SiblingCheck("ticketctl", "0.30.0", "i", "missing")])
    assert err is not None and "not found or not executable on PATH: ticketctl" in err.message


def test_missing_maps_to_tool_missing_naming_the_install_command() -> None:
    err = siblings.first_error([_check("missing")])
    assert isinstance(err, CliError) and err.code == "tool_missing" and err.exit_code == 12
    spec = siblings.SIBLING_BY_TOOL["agent-spawn"]
    assert err.details == {"tool": "agent-spawn", "install": spec.install}
    assert spec.install in err.message


def test_a_missing_agent_spawn_names_the_wtctl_requirement() -> None:
    """V-8: agent-spawn needs wtctl installed even with ``--worktree none``."""
    err = siblings.first_error([_check("missing")])
    assert err is not None and "wtctl" in err.message and "--worktree none" in err.message
    other = siblings.first_error([siblings.SiblingCheck("ticketctl", "0.30.0", "i", "missing")])
    assert other is not None and "wtctl" not in other.message


def test_too_old_maps_to_tool_too_old_with_minimum_found_and_install() -> None:
    err = siblings.first_error([_check("too_old", found="0.1.0")])
    assert isinstance(err, CliError) and err.code == "tool_too_old" and err.exit_code == 12
    spec = siblings.SIBLING_BY_TOOL["agent-spawn"]
    assert err.details == {
        "tool": "agent-spawn",
        "minimum": spec.minimum,
        "found": "0.1.0",
        "install": spec.install,
    }


def test_unreadable_maps_to_lower_failed_with_the_reason() -> None:
    err = siblings.first_error([_check("unreadable", reason="exit 3")])
    assert isinstance(err, CliError) and err.code == "lower_failed" and err.exit_code == 12
    assert "exit 3" in err.message and err.details["tool"] == "agent-spawn"


def test_a_missing_tool_is_reported_before_an_old_one() -> None:
    old = siblings.SiblingCheck("ticketctl", "0.30.0", "i", status="too_old", found="0.1.0")
    err = siblings.first_error([old, _check("missing")])
    assert err is not None and err.code == "tool_missing"


def test_present_ok_and_unverified_are_not_errors() -> None:
    assert siblings.first_error([_check("present"), _check("ok"), _check("unverified")]) is None
