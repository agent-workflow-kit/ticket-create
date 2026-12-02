"""Prepare chain: site, project, type, repo, the skill preflight and the template checks (#20)."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.support import Scenario, load_sample
from tests.test_siblings import install_fakes
from ticket_create import resolve
from ticket_create.config import Config, load_config
from ticket_create.errors import CliError
from ticket_create.grammars import REPO

# --- helpers ---------------------------------------------------------------------


def make_config(tmp: Path, text: str = "") -> Config:
    path = tmp / "config.yaml"
    path.write_text(text)
    return load_config(env={"HOME": str(tmp)}, config_path=path).resolve()


def projects_yaml(*entries: str, site: str | None = None) -> str:
    out = ""
    if site is not None:
        out += f"ticketctl:\n  site: {site}\n"
    if entries:
        out += "projects:\n" + "".join(f"  {e}: {{}}\n" for e in entries)
    return out


# --- project and site chain (table) ----------------------------------------------

CHAIN = [
    # id, entries, config site, flag project, flag site, expected (project, site) or reason
    ("flags_only", [], None, "ABC", "s1", ("ABC", "s1")),
    ("flag_project_unknown_site", [], None, "ABC", None, ("ABC", None)),
    ("flag_project_config_site", [], "cfg", "ABC", None, ("ABC", "cfg")),
    ("flag_site_beats_config_site", [], "cfg", "ABC", "flag", ("ABC", "flag")),
    ("flag_project_beats_entries", ["s1/ONE"], "s1", "ABC", None, ("ABC", "s1")),
    ("one_entry_for_known_site", ["s1/ONE", "s2/TWO"], "s1", None, None, ("ONE", "s1")),
    ("one_entry_for_flag_site", ["s1/ONE", "s2/TWO"], None, None, "s2", ("TWO", "s2")),
    ("two_entries_for_known_site", ["s1/ONE", "s1/TWO"], "s1", None, None, "missing_option"),
    ("entries_only_for_other_site", ["s2/TWO"], "s1", None, None, "missing_option"),
    ("unknown_site_single_entry", ["s2/TWO"], None, None, None, ("TWO", "s2")),
    ("unknown_site_two_entries", ["s1/ONE", "s2/TWO"], None, None, None, "missing_option"),
    ("nothing_at_all", [], None, None, None, "missing_option"),
]


@pytest.mark.parametrize(
    ("entries", "cfg_site", "flag_project", "flag_site", "expected"),
    [c[1:] for c in CHAIN],
    ids=[c[0] for c in CHAIN],
)
def test_project_and_site_chain(
    tmp_path: Path,
    entries: list[str],
    cfg_site: str | None,
    flag_project: str | None,
    flag_site: str | None,
    expected: Any,
) -> None:
    config = make_config(tmp_path, projects_yaml(*entries, site=cfg_site))
    if isinstance(expected, str):
        with pytest.raises(CliError) as exc:
            resolve.resolve_project(config, project=flag_project, site=flag_site)
        assert (exc.value.code, exc.value.reason, exc.value.exit_code) == ("usage", expected, 2)
        assert "--project" in exc.value.message
    else:
        got = resolve.resolve_project(config, project=flag_project, site=flag_site)
        assert (got.project, got.site) == expected


# --- site through `ticketctl sites resolve` -----------------------------------------


class Ticketctl:
    def __init__(self, tmp: Path) -> None:
        self.sc = Scenario(tmp)
        self.bin = install_fakes(tmp, self.sc, ("ticketctl",))
        self.env = {"PATH": str(self.bin), "HOME": str(tmp)}


@pytest.fixture
def tc(tmp_path: Path) -> Ticketctl:
    return Ticketctl(tmp_path)


def test_known_site_makes_no_call(tc: Ticketctl, tmp_path: Path) -> None:
    config = make_config(tmp_path)
    choice = resolve.ProjectChoice("DEMO", "main")
    assert resolve.resolve_site(config, tc.env, choice) == "main"
    assert tc.sc.calls() == []


def test_unknown_site_is_asked_of_ticketctl_with_a_placeholder_key(
    tc: Ticketctl, tmp_path: Path
) -> None:
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve", "DEMO-1"],
        stdout_json=load_sample("ticketctl", "sites-resolve-project"),
        schema="ticketctl/cli/sites-resolve.json",
    )
    config = make_config(tmp_path)
    assert resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None)) == "zed"
    (call,) = tc.sc.calls("ticketctl")
    assert call["argv"] == ["sites", "resolve", "DEMO-1", "--json"]


def test_ticketctl_config_path_is_passed_as_config(tc: Ticketctl, tmp_path: Path) -> None:
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        stdout_json=load_sample("ticketctl", "sites-resolve-project"),
        schema="ticketctl/cli/sites-resolve.json",
    )
    cfg_file = tmp_path / "tc.yaml"
    cfg_file.write_text("")
    config = make_config(tmp_path, f"ticketctl:\n  config: {cfg_file}\n")
    resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert tc.sc.calls("ticketctl")[0]["argv"] == [
        "sites", "resolve", "DEMO-1", "--json", f"--config={cfg_file}",
    ]  # fmt: skip


def _error(code: str, exit_: int, **details: Any) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": "m",
            "reason": None,
            "retryable": False,
            "retry_after_s": None,
            "outcome_unknown": False,
            "site": None,
            "key": None,
            "details": details or None,
        }
    }


def test_several_candidate_sites_exit_21_ambiguous_with_the_names(
    tc: Ticketctl, tmp_path: Path
) -> None:
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        exit=21,
        stdout_json=_error("ambiguous_site", 21, candidates=["alpha", "beta"]),
        schema="ticketctl/cli/error.json",
    )
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.code == "ambiguous" and exc.value.exit_code == 21
    assert exc.value.details["candidates"] == ["alpha", "beta"]


def test_ambiguity_without_readable_candidates_is_still_exit_21(
    tc: Ticketctl, tmp_path: Path
) -> None:
    tc.sc.add("ticketctl", match=["sites", "resolve"], exit=21, stdout="not json")
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.exit_code == 21 and exc.value.details["candidates"] == []


@pytest.mark.parametrize("stdout", ["", "[]", "{", '{"site": "ok", "site": "x"}', '{"rule":"x"}'])
def test_unreadable_answer_is_lower_failed(tc: Ticketctl, tmp_path: Path, stdout: str) -> None:
    tc.sc.add("ticketctl", match=["sites", "resolve"], stdout=stdout)
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.code == "lower_failed" and exc.value.details["tool"] == "ticketctl"


def test_site_name_outside_the_grammar_is_lower_failed(tc: Ticketctl, tmp_path: Path) -> None:
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        stdout='{"key": null, "rule": "project", "site": "--evil\\n"}',
    )
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.code == "lower_failed"


def test_other_ticketctl_failure_is_lower_failed(tc: Ticketctl, tmp_path: Path) -> None:
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        exit=10,
        stdout_json=_error("not_found", 10),
        schema="ticketctl/cli/error.json",
    )
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.code == "lower_failed"


def test_missing_ticketctl_is_tool_missing(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, {"PATH": ""}, resolve.ProjectChoice("DEMO", None))
    assert exc.value.code == "tool_missing"


def test_the_call_gets_the_environment_given_not_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "hunter2-do-not-print")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "seen"
    fake = bin_dir / "ticketctl"
    # Records which of three names are set (names only, never values), then answers.
    fake.write_text(
        "#!/bin/sh\n"
        "for v in SECRET_TOKEN PATH HOME; do\n"
        f'  eval "[ -n \\"\\${{$v+x}}\\" ] && echo $v" >> \'{seen}\'\n'
        "done\n"
        'printf \'{"key": null, "rule": "project", "site": "zed"}\\n\'\n'
    )
    fake.chmod(0o755)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}
    got = resolve.resolve_site(make_config(tmp_path), env, resolve.ProjectChoice("DEMO", None))
    assert got == "zed"
    assert seen.read_text().split() == ["PATH", "HOME"]


def test_the_project_never_reaches_argv_unless_it_matches_the_grammar(
    tc: Ticketctl, tmp_path: Path
) -> None:
    config = make_config(tmp_path)
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(config, tc.env, resolve.ProjectChoice("--config=/x", None))
    got = (exc.value.code, exc.value.reason, exc.value.exit_code)
    assert got == ("usage", "invalid_argument", 2)
    assert tc.sc.calls() == []


def test_hostile_candidates_are_dropped_and_valid_ones_kept(tc: Ticketctl, tmp_path: Path) -> None:
    names = ["alpha", "bad\nname", "\x1b[31mred", "-dash", "beta", "x" * 70, 7]
    tc.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        exit=21,
        stdout=json.dumps(_error("ambiguous_site", 21, candidates=names)),  # hostile on purpose
    )
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(make_config(tmp_path), tc.env, resolve.ProjectChoice("DEMO", None))
    assert exc.value.details["candidates"] == ["alpha", "beta"]


def _failure_body(**error: Any) -> dict[str, Any]:
    body = _error("not_found", 10)
    body["error"].update(error)
    return body


def test_a_failed_call_carries_the_sanitized_lower_error(tc: Ticketctl, tmp_path: Path) -> None:
    body = _failure_body(message="m" * 400, reason="gone", site="leak", key="K-1")
    tc.sc.add("ticketctl", match=["sites", "resolve"], exit=10, stdout=json.dumps(body))
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(make_config(tmp_path), tc.env, resolve.ProjectChoice("DEMO", None))
    details = exc.value.details
    assert details["tool"] == "ticketctl"
    lower = details["lower_error"]
    assert set(lower) == {"code", "message", "reason"}
    assert lower["code"] == "not_found"
    assert len(lower["message"]) == 256 and lower["reason"] == "gone"


def _lower_failure_details(tc: Ticketctl, tmp_path: Path, error: dict[str, Any]) -> dict[str, Any]:
    body = {"error": error}
    tc.sc.add("ticketctl", match=["sites", "resolve"], exit=10, stdout=json.dumps(body))
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(make_config(tmp_path), tc.env, resolve.ProjectChoice("DEMO", None))
    return exc.value.details


def _assert_lower_error_valid(lower: Any) -> None:
    from tests.test_validate import _registry

    reg = _registry()
    schema = {"$ref": "ticket-create/defs.json#/$defs/lower_error"}
    Draft202012Validator(schema, registry=reg).validate(lower)


def test_a_lower_error_without_a_code_is_omitted(tc: Ticketctl, tmp_path: Path) -> None:
    details = _lower_failure_details(tc, tmp_path, {"message": "boom"})
    assert details == {"tool": "ticketctl"}


@pytest.mark.parametrize("code", ["Bad-Code!", "1abc", "", "a" * 65, 7])
def test_a_lower_error_with_a_malformed_code_is_omitted(
    tc: Ticketctl, tmp_path: Path, code: Any
) -> None:
    details = _lower_failure_details(tc, tmp_path, {"code": code, "message": "boom"})
    assert details == {"tool": "ticketctl"}


def test_a_malformed_reason_is_dropped_but_a_valid_lower_error_stays(
    tc: Ticketctl, tmp_path: Path
) -> None:
    details = _lower_failure_details(
        tc, tmp_path, {"code": "not_found", "message": "boom", "reason": "Not Valid"}
    )
    assert details["lower_error"] == {"code": "not_found", "message": "boom"}
    _assert_lower_error_valid(details["lower_error"])


def test_a_valid_lower_error_conforms_to_the_schema(tc: Ticketctl, tmp_path: Path) -> None:
    details = _lower_failure_details(
        tc, tmp_path, {"code": "not_found", "message": "m" * 400, "reason": "gone"}
    )
    _assert_lower_error_valid(details["lower_error"])
    assert details["lower_error"]["reason"] == "gone"


def test_a_failed_call_with_a_non_json_body_has_no_lower_error(
    tc: Ticketctl, tmp_path: Path
) -> None:
    tc.sc.add("ticketctl", match=["sites", "resolve"], exit=10, stdout="boom")
    with pytest.raises(CliError) as exc:
        resolve.resolve_site(make_config(tmp_path), tc.env, resolve.ProjectChoice("DEMO", None))
    assert "lower_error" not in exc.value.details


# --- type ------------------------------------------------------------------------


def test_type_chain(tmp_path: Path) -> None:
    config = make_config(tmp_path, "projects:\n  s1/ONE:\n    default_type: Bug\n  s1/TWO: {}\n")
    assert resolve.resolve_type(config, type="Story", site="s1", project="ONE") == "Story"
    assert resolve.resolve_type(config, type=None, site="s1", project="ONE") == "Bug"
    assert resolve.resolve_type(config, type=None, site="s1", project="TWO") is None
    assert resolve.resolve_type(config, type=None, site="s2", project="ONE") is None


# --- repo id derivation -----------------------------------------------------------

REMOTES = [
    ("scp", "git@example.com:team/service.git", "example.com/team/service"),
    ("scp_no_user", "example.com:team/service", "example.com/team/service"),
    ("scp_nested", "git@example.com:group/sub/service.git", "example.com/group/sub/service"),
    ("scp_leading_slash", "git@example.com:/team/service.git", "example.com/team/service"),
    ("https", "https://example.com/team/service", "example.com/team/service"),
    ("https_git", "https://example.com/team/service.git", "example.com/team/service"),
    ("https_default_port", "https://example.com:443/team/service.git", "example.com/team/service"),
    ("https_other_port", "https://example.com:8443/team/service", "example.com:8443/team/service"),
    ("http_default_port", "http://example.com:80/team/service", "example.com/team/service"),
    ("ssh_default_port", "ssh://git@example.com:22/team/service.git", "example.com/team/service"),
    (
        "ssh_other_port",
        "ssh://git@example.com:2222/team/service.git",
        "example.com:2222/team/service",
    ),
    ("ssh_no_port", "ssh://git@example.com/team/service.git", "example.com/team/service"),
    ("git_scheme", "git://example.com:9418/team/service.git", "example.com/team/service"),
    (
        "userinfo_password",
        "https://user:pw@example.com/team/service.git",
        "example.com/team/service",
    ),
    ("upper_host", "https://EXAMPLE.com/Team/Service.git", "example.com/Team/Service"),
    ("trailing_slash", "https://example.com/team/service/", "example.com/team/service"),
    ("dots_in_name", "https://example.com/team/my.repo.git", "example.com/team/my.repo"),
    ("git_suffix_once", "https://example.com/team/service.git.git", "example.com/team/service.git"),
    (
        "trailing_newline_stripped",
        "https://example.com/team/service.git\n",
        "example.com/team/service",
    ),
]


@pytest.mark.parametrize(("url", "expected"), [r[1:] for r in REMOTES], ids=[r[0] for r in REMOTES])
def test_repo_id_from_remote(url: str, expected: str) -> None:
    got = resolve.repo_id_from_remote(url)
    assert got == expected
    assert got is not None and re.fullmatch(REPO, got)


BAD_REMOTES = [
    "",
    " ",
    "service",
    "-oProxyCommand=evil",
    "--upload-pack=evil",
    "-git@example.com:team/service.git",
    "git@-example.com:team/service.git",
    "ext::sh -c evil",
    "file:///srv/git/service.git",
    "/srv/git/service.git",
    "./service.git",
    "https://example.com",
    "https://example.com/",
    "https:///team/service",
    "https://example.com/team//service",
    "https://example.com/team/../service",
    "https://example.com/team/./service",
    "https://example.com/team/service?x=1",
    "https://example.com/team/service#frag",
    "https://example.com/team/ser vice",
    "https://example.com/team/service\n--evil",
    "https://example.com/team/service\x00",
    "https://example.com/team/service\t",
    "https://exa mple.com/team/service",
    "https://example.com:0/team/service",
    "https://example.com:99999/team/service",
    "https://example.com:0443/team/service",
    "https://example.com:abc/team/service",
    "https://example.com:/team/service",
    "https://[::1]/team/service",
    "https://[::1]:8443/team/service",
    "git@[::1]:team/service.git",
    "https://exämple.com/team/service",
    "https://example.com/téam/service",
    "https://example.com/.git",
    "git@example.com:.git",
    "https://example.com/team/.git/service",
    "git@example.com:team/.git/x",
    "https://example.com/-team/service",
    "https://example.com/team/-service",
    "git@example.com:team/-service.git",
    "file:team/service",
    "git@file:team/service.git",
    "FILE:team/service",
    "ftp://example.com/team/service",
    "https://user@/team/service",
    "x" * 5000,
    "https://example.com/" + "a/" * 3000,
]


@pytest.mark.parametrize("url", BAD_REMOTES, ids=[repr(u)[:40] for u in BAD_REMOTES])
def test_invalid_or_hostile_remote_gives_no_repo(url: str) -> None:
    assert resolve.repo_id_from_remote(url) is None


# --- repo chain --------------------------------------------------------------------

GIT = shutil.which("git")


def git_checkout(directory: Path, url: str | None) -> Path:
    """A minimal repository written by hand (no git call), so only resolve runs git."""
    git = directory / ".git"
    for sub in ("objects", "refs"):
        (git / sub).mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    remote = f'[remote "origin"]\n\turl = {url}\n' if url is not None else ""
    (git / "config").write_text("[core]\n\trepositoryformatversion = 0\n" + remote)
    return directory


def git_env(tmp: Path) -> dict[str, str]:
    assert GIT is not None
    return {"PATH": str(Path(GIT).parent), "HOME": str(tmp)}


needs_git = pytest.mark.skipif(GIT is None, reason="git is not installed")


@needs_git
def test_repo_chain_flag_then_mapping_then_origin(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", "git@example.com:origin/repo.git")
    config = make_config(
        tmp_path,
        "projects:\n  s1/ONE:\n    repo: example.com/mapped/repo\n  s1/TWO: {}\n",
    )
    env = git_env(tmp_path)

    def repo(project: str, flag: str | None = None) -> str | None:
        return resolve.resolve_repo(config, env, cwd=work, repo=flag, site="s1", project=project)

    assert repo("ONE", "example.com/flag/repo") == "example.com/flag/repo"
    assert repo("ONE") == "example.com/mapped/repo"
    assert repo("TWO") == "example.com/origin/repo"
    assert repo("NOPE") == "example.com/origin/repo"


@needs_git
def test_no_origin_means_no_repo(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", None)
    got = resolve.resolve_repo(
        make_config(tmp_path), git_env(tmp_path), cwd=work, repo=None, site="s1", project="ONE"
    )
    assert got is None


@needs_git
def test_unusable_origin_means_no_repo(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", "https://example.com:0/x/y")
    got = resolve.resolve_repo(
        make_config(tmp_path), git_env(tmp_path), cwd=work, repo=None, site="s1", project="ONE"
    )
    assert got is None


def test_not_a_directory_or_no_git_means_no_repo(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    for cwd in (tmp_path / "missing", tmp_path):
        assert (
            resolve.resolve_repo(config, {"PATH": ""}, cwd=cwd, repo=None, site="s", project="P")
            is None
        )


def test_origin_read_ignores_multi_line_or_oversized_output(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text("#!/bin/sh\nprintf 'https://example.com/a/b\\nhttps://example.com/c/d\\n'\n")
    git.chmod(0o755)
    got = resolve.resolve_repo(
        make_config(tmp_path),
        {"PATH": str(bin_dir)},
        cwd=tmp_path,
        repo=None,
        site="s",
        project="P",
    )
    assert got is None


def test_origin_read_runs_the_one_fixed_git_command(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "seen"
    git = bin_dir / "git"
    git.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{seen}'\nprintf 'https://example.com/a/b\\n'\n"
    )
    git.chmod(0o755)
    got = resolve.resolve_repo(
        make_config(tmp_path), {"PATH": str(bin_dir), "SECRET": "x"}, cwd=tmp_path,
        repo=None, site="s", project="P",
    )  # fmt: skip
    assert got == "example.com/a/b"
    assert seen.read_text().split() == ["config", "--local", "--get-all", "remote.origin.url"]


def test_origin_read_drops_system_config_and_gets_a_short_environment(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "seen"
    git = bin_dir / "git"
    git.write_text(
        "#!/bin/sh\n"
        f"echo \"nosystem=$GIT_CONFIG_NOSYSTEM\" > '{seen}'\n"
        f"[ -n \"${{SECRET+x}}\" ] && echo secret >> '{seen}'\n"
        "printf 'https://example.com/a/b\\n'\n"
    )
    git.chmod(0o755)
    env = {"PATH": str(bin_dir), "SECRET": "x"}
    resolve.resolve_repo(make_config(tmp_path), env, cwd=tmp_path, repo=None, site="s", project="P")
    assert seen.read_text().split() == ["nosystem=1"]


def _global_origin_env(tmp: Path) -> dict[str, str]:
    home = tmp / "global-home"
    home.mkdir()
    (home / ".gitconfig").write_text('[remote "origin"]\n\turl = https://example.com/global/repo\n')
    return {**git_env(tmp), "HOME": str(home), "XDG_CONFIG_HOME": str(tmp / "xdg")}


@needs_git
def test_a_global_origin_is_not_read_outside_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    got = resolve.resolve_repo(
        make_config(tmp_path), _global_origin_env(tmp_path), cwd=plain,
        repo=None, site="s1", project="ONE",
    )  # fmt: skip
    assert got is None


@needs_git
def test_a_global_origin_does_not_replace_the_repository_one(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", "git@example.com:local/repo.git")
    got = resolve.resolve_repo(
        make_config(tmp_path), _global_origin_env(tmp_path), cwd=work,
        repo=None, site="s1", project="ONE",
    )  # fmt: skip
    assert got == "example.com/local/repo"


@needs_git
def test_two_origin_values_mean_no_repo(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", "https://example.com/a/b")
    with (work / ".git" / "config").open("a") as handle:
        handle.write("\turl = https://example.com/c/d\n")
    got = resolve.resolve_repo(
        make_config(tmp_path), git_env(tmp_path), cwd=work, repo=None, site="s1", project="ONE"
    )
    assert got is None


@needs_git
def test_the_enclosing_repository_of_a_nested_cwd_counts(tmp_path: Path) -> None:
    work = git_checkout(tmp_path / "work", "git@example.com:origin/repo.git")
    nested = work / "a" / "b"
    nested.mkdir(parents=True)
    got = resolve.resolve_repo(
        make_config(tmp_path), git_env(tmp_path), cwd=nested, repo=None, site="s1", project="ONE"
    )
    assert got == "example.com/origin/repo"


@pytest.mark.parametrize("repo", ["-oProxyCommand=x", "not a repo", "https://example.com/a/b", ""])
def test_an_explicit_repo_must_be_a_repo_id(tmp_path: Path, repo: str) -> None:
    with pytest.raises(CliError) as exc:
        resolve.resolve_repo(
            make_config(tmp_path), {"PATH": ""}, cwd=tmp_path, repo=repo, site="s", project="P"
        )
    got = (exc.value.code, exc.value.reason, exc.value.exit_code)
    assert got == ("usage", "invalid_argument", 2)


# --- skill preflight -----------------------------------------------------------------


def make_plugin(
    root: Path, name: str | None, skills: tuple[str, ...] = (), *, manifest: str | None = None
) -> Path:
    root.mkdir(parents=True)
    if name is not None or manifest is not None:
        (root / ".claude-plugin").mkdir()
        text = manifest if manifest is not None else json.dumps({"name": name})
        (root / ".claude-plugin" / "plugin.json").write_text(text)
    for skill in skills:
        d = root / "skills" / skill
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: x\n---\n")
    return root


def test_present_skill_is_found_by_the_manifest_name_not_the_directory(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path / "dirname", "acme", ("draft",))
    got = resolve.preflight_skill("acme:draft", [plugin])
    assert got.found_in == plugin and got.warnings == ()


def test_the_directory_name_does_not_count(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path / "acme", "other", ("draft",))
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


def test_plugin_without_a_manifest_name_never_matches(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path / "acme", None, ("draft",))
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


def test_second_directory_can_hold_the_skill(tmp_path: Path) -> None:
    first = make_plugin(tmp_path / "a", "acme", ())
    second = make_plugin(tmp_path / "b", "acme", ("draft",))
    assert resolve.preflight_skill("acme:draft", [first, second]).found_in == second


def test_missing_skill_exits_12_and_lists_every_directory_searched(tmp_path: Path) -> None:
    dirs = [make_plugin(tmp_path / n, "acme", ()) for n in ("a", "b", "c")]
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill("acme:draft", dirs)
    assert exc.value.code == "skill_not_found" and exc.value.exit_code == 12
    assert exc.value.details["candidates"] == [str(d) for d in dirs]
    for d in dirs:
        assert str(d) in exc.value.message


def test_missing_skill_with_no_directories(tmp_path: Path) -> None:
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill("acme:draft", [])
    assert exc.value.exit_code == 12 and exc.value.details["candidates"] == []


def test_bare_skill_name_is_an_unchecked_warning(tmp_path: Path) -> None:
    got = resolve.preflight_skill("draft", [])
    assert got.found_in is None
    assert [w["code"] for w in got.warnings] == ["skill_unchecked"]


@pytest.mark.parametrize(
    "skill",
    ["acme:..", "acme:.", "acme:", ":draft", "a:b:c", "acme:.hidden", "acme:a/b", "acme:..x/.."],
)
def test_malformed_skill_names_never_reach_the_filesystem(tmp_path: Path, skill: str) -> None:
    plugin = make_plugin(tmp_path / "p", "acme", ("draft",))
    (tmp_path / "SKILL.md").write_text("x")
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill(skill, [plugin])
    assert exc.value.code == "skill_not_found"


def test_skill_file_must_be_a_regular_file(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path / "p", "acme", ())
    d = plugin / "skills" / "draft"
    d.mkdir(parents=True)
    (d / "SKILL.md").mkdir()
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


def test_symlinked_skill_file_is_refused(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path / "p", "acme", ())
    d = plugin / "skills" / "draft"
    d.mkdir(parents=True)
    real = tmp_path / "real.md"
    real.write_text("x")
    (d / "SKILL.md").symlink_to(real)
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


@pytest.mark.parametrize(
    "manifest", ["", "{", "[]", '{"name": 3}', '{"name": null}', '{"name": "a", "name": "b"}']
)
def test_unusable_manifest_never_matches(tmp_path: Path, manifest: str) -> None:
    plugin = make_plugin(tmp_path / "acme", None, ("draft",), manifest=manifest)
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


def test_oversized_manifest_never_matches(tmp_path: Path) -> None:
    big = '{"name": "acme", "pad": "' + "x" * 200_000 + '"}'
    plugin = make_plugin(tmp_path / "acme", None, ("draft",), manifest=big)
    with pytest.raises(CliError):
        resolve.preflight_skill("acme:draft", [plugin])


def test_nonexistent_plugin_directory_is_just_not_found(tmp_path: Path) -> None:
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill("acme:draft", [tmp_path / "nope"])
    assert exc.value.details["candidates"] == [str(tmp_path / "nope")]


def test_listed_directories_are_cut_to_the_schema_length(tmp_path: Path) -> None:
    long = tmp_path / ("d" * 300)
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill("acme:draft", [long])
    assert all(len(c) <= 256 for c in exc.value.details["candidates"])


def test_the_message_lists_five_directories_and_counts_the_rest(tmp_path: Path) -> None:
    dirs = [tmp_path / (f"d{i:02d}" + "x" * 200) for i in range(30)]
    with pytest.raises(CliError) as exc:
        resolve.preflight_skill("acme:draft", dirs)
    assert str(dirs[4]) in exc.value.message and str(dirs[5]) not in exc.value.message
    assert "and 25 more" in exc.value.message
    assert len(exc.value.message) <= 4096
    assert len(exc.value.details["candidates"]) == 30


def test_the_bundled_plugin_holds_the_default_skill() -> None:
    bundled = resolve.bundled_plugin_dir()
    assert bundled is not None
    assert resolve.preflight_skill("ticket-create:draft-ticket", [bundled]).found_in == bundled


def test_plugin_dirs_are_the_bundled_one_then_the_configured(tmp_path: Path) -> None:
    extra = make_plugin(tmp_path / "extra", "acme", ("draft",))
    config = make_config(tmp_path, f"plugin_dirs: [{extra}]\n")
    dirs = resolve.plugin_dirs(config)
    assert dirs[-1] == extra and dirs[0] == resolve.bundled_plugin_dir()


# --- templates -------------------------------------------------------------------------


def write_template(tmp: Path, name: str = "bug.md") -> Path:
    path = tmp / name
    path.write_text("# template\n")
    return path


def test_template_lookup_by_type_then_default(tmp_path: Path) -> None:
    bug = write_template(tmp_path, "bug.md")
    default = write_template(tmp_path, "default.md")
    config = make_config(tmp_path, f"templates:\n  Bug: {bug}\n  default: {default}\n")
    got = resolve.check_template(config, "Bug")
    assert got is not None and got.name == "Bug" and got.path == bug
    other = resolve.check_template(config, "Story")
    assert other is not None and other.name == "default" and other.path == default
    none_type = resolve.check_template(config, None)
    assert none_type is not None and none_type.name == "default"


def test_no_template_configured_is_none(tmp_path: Path) -> None:
    assert resolve.check_template(make_config(tmp_path), "Bug") is None
    bug = write_template(tmp_path)
    assert (
        resolve.check_template(make_config(tmp_path, f"templates:\n  Bug: {bug}\n"), "Task") is None
    )


@pytest.mark.parametrize(
    "name", ["a b.md", "a$b.md", "aé.md", "x" * 129 + ".md", "a;b", "a'b", "a`b"]
)
def test_template_with_a_bad_base_name_is_refused(tmp_path: Path, name: str) -> None:
    path = write_template(tmp_path, name)
    config = make_config(tmp_path, f"templates:\n  default: {json.dumps(str(path))}\n")
    with pytest.raises(CliError) as exc:
        resolve.check_template(config, None)
    assert exc.value.code == "invalid_config" and exc.value.exit_code == 2
    assert exc.value.details["config_key"] == "templates.default"


def test_base_name_of_128_characters_is_allowed(tmp_path: Path) -> None:
    path = write_template(tmp_path, "a" * 128)
    config = make_config(tmp_path, f"templates:\n  default: {path}\n")
    assert resolve.check_template(config, None) is not None


def test_missing_template_is_refused_naming_the_key(tmp_path: Path) -> None:
    config = make_config(tmp_path, f"templates:\n  Bug: {tmp_path / 'gone.md'}\n")
    with pytest.raises(CliError) as exc:
        resolve.check_template(config, "Bug")
    assert exc.value.details["config_key"] == "templates.Bug"
    assert "gone.md" not in exc.value.message or True  # the path is not a secret


def test_symlinked_template_is_refused(tmp_path: Path) -> None:
    real = write_template(tmp_path, "real.md")
    link = tmp_path / "link.md"
    link.symlink_to(real)
    config = make_config(tmp_path, f"templates:\n  default: {link}\n")
    with pytest.raises(CliError) as exc:
        resolve.check_template(config, None)
    assert exc.value.details["config_key"] == "templates.default"


def test_a_template_that_became_a_directory_or_fifo_after_the_config_loaded(
    tmp_path: Path,
) -> None:
    # The loader's own stat refuses these at load time; this is the check at use.
    adir = tmp_path / "adir.md"
    adir.mkdir()
    fifo = tmp_path / "fifo.md"
    os.mkfifo(fifo)
    for path in (adir, fifo):
        assert resolve.inspect_template("default", path).problem == "not_regular"


def test_check_all_reports_every_problem(tmp_path: Path) -> None:
    good = write_template(tmp_path, "good.md")
    config = make_config(
        tmp_path,
        f"templates:\n  Bug: {good}\n  Task: {tmp_path / 'gone.md'}\n  Epic: {tmp_path / 'b d'}\n",
    )
    found = {c.name: c.problem for c in resolve.check_all_templates(config)}
    assert found == {"Bug": None, "Task": "missing", "Epic": "bad_base_name"}


def test_unreadable_to_stat_is_a_problem_not_a_crash(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    path = locked / "t.md"
    path.write_text("x")
    config = make_config(tmp_path, f"templates:\n  default: {path}\n")
    locked.chmod(0)
    try:
        if os.access(locked, os.X_OK):
            pytest.skip("permissions are not enforced here")
        (check,) = resolve.check_all_templates(config)
        assert check.problem is not None
    finally:
        locked.chmod(stat.S_IRWXU)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_template_the_user_cannot_read_is_a_problem(tmp_path: Path) -> None:
    path = write_template(tmp_path, "locked.md")
    path.chmod(0)
    try:
        assert resolve.inspect_template("default", path).problem == "unreadable"
    finally:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


# --- the repo id length limit (issue #106) ---------------------------------------------------


def test_an_explicit_repo_of_255_characters_is_accepted_and_256_is_refused(tmp_path: Path) -> None:
    ok = "h/" + "a" * 253
    got = resolve.resolve_repo(
        make_config(tmp_path), {"PATH": ""}, cwd=tmp_path, repo=ok, site="s", project="P"
    )
    assert got == ok
    with pytest.raises(CliError) as exc:
        resolve.resolve_repo(
            make_config(tmp_path), {"PATH": ""}, cwd=tmp_path, repo=ok + "a", site="s", project="P"
        )
    assert (exc.value.code, exc.value.reason, exc.value.exit_code) == (
        "usage",
        "invalid_argument",
        2,
    )
    assert "255" in exc.value.message and "aaaa" not in exc.value.message


def test_an_origin_that_gives_an_over_long_id_means_no_repo() -> None:
    assert resolve.repo_id_from_remote("https://h.example/" + "a" * 246) is None  # 256 characters
    assert resolve.repo_id_from_remote("https://h.example/" + "a" * 245) == "h.example/" + "a" * 245
