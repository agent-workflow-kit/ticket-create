"""The Prepare chain of ``draft`` that needs no network (interface: Draft order, step 1).

Site, project, type and repo resolution, the skill preflight and the template checks. Each
function takes what it needs (the effective ``Config``, an explicit environment) and either
returns plain data or raises the ``CliError`` the interface names: exit 2 ``missing_option``,
exit 21 ``ambiguous``, exit 12 ``skill_not_found``, ``tool_missing`` or ``lower_failed``, exit 2
``invalid_config`` for a template. ``draft`` (#27), the prompt and prefetch (#22, #23) and the
launch (#25) call these; ``validate`` calls the skill and template checks.

Untrusted text handled here: a git remote URL (``repo_id_from_remote``), ticketctl's answer to
``sites resolve`` and the plugin manifests. None of it reaches a shell or an option: the one git
call is a fixed argv, and a derived repo id has already passed the repo-id grammar.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import artifact, gateway, grammars, siblings
from .config import Config
from .errors import CliError, usage_error
from .sanitize import sanitize

MAX_CANDIDATE = 256  # schemas/defs.json: error_details.candidates items maxLength
MAX_CANDIDATES = 200
_CODE = r"[a-z][a-z0-9_]{0,63}"  # schemas/defs.json: $defs/code
CALL_TIMEOUT = 60.0
MAX_CALL_OUTPUT = 1024 * 1024
PLACEHOLDER_NUMBER = 1  # ``sites resolve <PROJECT>-1``: the number is a placeholder

# --- project and site --------------------------------------------------------------


@dataclass(frozen=True)
class ProjectChoice:
    """The project and, when it is already known, its site (``None``: ask ticketctl)."""

    project: str
    site: str | None


def resolve_project(config: Config, *, project: str | None, site: str | None) -> ProjectChoice:
    """``--project``, else the single configured ``<site>/<KEY>`` entry (interface: Prepare).

    The site is ``--site``, else ``ticketctl.site``. With a known site the entry must be the one
    entry for that site; with an unknown site it must be the only entry at all (and gives its
    site). Anything else is exit 2 ``missing_option`` naming ``--project``.
    """
    known = site if site is not None else config.ticketctl_site
    if project is not None:
        return ProjectChoice(project, known)
    entries = [name.split("/", 1) for name in config.projects]
    if known is not None:
        mine = [key for entry_site, key in entries if entry_site == known]
        if len(mine) == 1:
            return ProjectChoice(mine[0], known)
    elif len(entries) == 1:
        entry_site, key = entries[0]
        return ProjectChoice(key, entry_site)
    raise usage_error(
        "missing_option",
        "cannot choose the project: pass --project (the config names no single project for "
        "this site)",
    )


def resolve_site(config: Config, env: Mapping[str, str], choice: ProjectChoice) -> str:
    """The site of ``choice``, asking ticketctl when the chain left it unknown."""
    if choice.site is not None:
        return choice.site
    return _ticketctl_sites_resolve(config, env, choice.project)


# TODO(#21): the ticketctl client owns every ticketctl read; move this call there and keep the
# signature (project in, site out, ``CliError`` for exit 21 and lower failures).
def _ticketctl_sites_resolve(config: Config, env: Mapping[str, str], project: str) -> str:
    """``ticketctl sites resolve <PROJECT>-1 --json`` (offline: ticketctl's own site rules).

    The project must fullmatch the project grammar before it is placed in argv (a value such as
    ``--config=/x`` is refused, never passed on).
    """
    if re.fullmatch(grammars.PROJECT, project) is None:
        raise usage_error("invalid_argument", "--project does not match the project grammar")
    argv = ["ticketctl", "sites", "resolve", f"{project}-{PLACEHOLDER_NUMBER}", "--json"]
    if config.ticketctl_config is not None:
        argv += ["--config", str(config.ticketctl_config)]
    got = gateway.run(argv, env=dict(env), timeout=CALL_TIMEOUT, max_output=MAX_CALL_OUTPUT)
    if got.not_found:
        tool = siblings.SIBLING_BY_TOOL["ticketctl"]
        raise CliError(
            "tool_missing",
            f"ticketctl was not found on PATH. Install with: {tool.install}",
            details={"tool": tool.tool, "install": tool.install},
        )
    body = _json_object(got.stdout) if not (got.truncated or got.incomplete) else None
    if got.returncode == 21:
        raise CliError(
            "ambiguous",
            "several sites match the project: pass --site",
            details={"candidates": _candidates(body)},
        )
    if got.returncode == 0 and body is not None:
        site = body.get("site")
        if isinstance(site, str) and re.fullmatch(grammars.SITE, site):
            return site
    details: dict[str, Any] = {"tool": "ticketctl"}
    lower = _lower_error(body)
    if lower:
        details["lower_error"] = lower
    raise CliError("lower_failed", "ticketctl sites resolve gave no usable site", details=details)


def _lower_error(body: Mapping[str, Any] | None) -> dict[str, str]:
    """ticketctl's error as schemas/defs.json ``lower_error``, or ``{}`` without a valid code.

    ``message`` is sanitized and capped; ``reason`` is kept only when it is itself a valid code.
    """
    error = body.get("error") if body else None
    if not isinstance(error, Mapping):
        return {}
    code = error.get("code")
    if not isinstance(code, str) or not re.fullmatch(_CODE, code):
        return {}
    lower = {"code": code}
    message = error.get("message")
    if isinstance(message, str):
        lower["message"] = sanitize(message)[:MAX_CANDIDATE]
    reason = error.get("reason")
    if isinstance(reason, str) and re.fullmatch(_CODE, reason):
        lower["reason"] = reason
    return lower


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        return gateway.parse_sibling_json(text)
    except gateway.SiblingOutputError:
        return None


def _candidates(body: Mapping[str, Any] | None) -> list[str]:
    """The candidate names of ticketctl's error envelope, tolerantly (none when unreadable)."""
    error = body.get("error") if body else None
    details = error.get("details") if isinstance(error, Mapping) else None
    names = details.get("candidates") if isinstance(details, Mapping) else None
    if not isinstance(names, list):
        return []
    items = [n for n in names if isinstance(n, str) and re.fullmatch(grammars.SITE, n)]
    return items[:MAX_CANDIDATES]


# --- type and repo ----------------------------------------------------------------------


def resolve_type(config: Config, *, type: str | None, site: str, project: str) -> str | None:
    """``--type``, else ``projects.<site>/<KEY>.default_type``, else none."""
    if type is not None:
        return type
    entry = config.projects.get(f"{site}/{project}")
    return entry.default_type if entry is not None else None


def resolve_repo(
    config: Config,
    env: Mapping[str, str],
    *,
    cwd: str | os.PathLike[str],
    repo: str | None,
    site: str,
    project: str,
) -> str | None:
    """``--repo``, then ``projects.<site>/<KEY>.repo``, then the cwd's ``origin``, then none."""
    if repo is not None:
        if re.fullmatch(grammars.REPO, repo) is None:
            raise usage_error("invalid_argument", "--repo is not a repo id (host/path)")
        return repo
    entry = config.projects.get(f"{site}/{project}")
    if entry is not None and entry.repo is not None:
        return entry.repo
    url = _origin_url(env, cwd)
    return repo_id_from_remote(url) if url is not None else None


ORIGIN_TIMEOUT = 10.0
MAX_ORIGIN_OUTPUT = 4096
_GIT_ENV_NAMES = ("PATH", "HOME", "XDG_CONFIG_HOME", "LANG")
_GIT_FIXED_ENV = {"GIT_CONFIG_NOSYSTEM": "1"}


def _origin_url(env: Mapping[str, str], cwd: str | os.PathLike[str]) -> str | None:
    """The raw ``remote.origin.url`` of the repository around ``cwd``, or ``None``.

    One fixed argv, no shell, a short environment, the cwd as the working directory. Only the
    repository's own config is read (``--local``; the system config is switched off), so a global
    ``origin`` is never returned. Exactly one non-empty line is accepted; anything else (several
    values, truncated output, a failed call) is no repo.
    """
    git_env = {k: env[k] for k in _GIT_ENV_NAMES if k in env} | _GIT_FIXED_ENV
    got = gateway.run(
        ["git", "config", "--local", "--get-all", "remote.origin.url"],
        env=git_env,
        cwd=cwd,
        timeout=ORIGIN_TIMEOUT,
        max_output=MAX_ORIGIN_OUTPUT,
    )
    if not got.ok:
        return None
    text = got.stdout
    if not text.endswith("\n") or "\n" in text[:-1]:
        return None
    return text[:-1] or None


MAX_REMOTE = 2048
_DEFAULT_PORTS = {"ssh": 22, "https": 443, "http": 80, "git": 9418}
_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
_PORT = r"[1-9][0-9]{0,4}"
_PATH_SEGMENT = r"[A-Za-z0-9._-]+"
_URL = r"(?P<scheme>[a-z]+)://(?P<authority>[^/]*)(?P<path>/.*)"
# ``[user@]host:path``: the scp form (a colon before any slash, no scheme).
_SCP = r"(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^/:@\s]+):(?P<path>.*)"


def repo_id_from_remote(url: str) -> str | None:
    """A claude-session repo id from an ``origin`` URL, or ``None`` when it gives no valid one.

    The id is ``host[:port]/path``: the scheme, ``user@`` (and a password), a default port and one
    trailing ``.git`` are dropped, the host is lowercased, the scp form ``[user@]host:path``
    becomes ``host/path``. The grammar is strict and ASCII-only: a leading dash, whitespace or
    any control character, a query or fragment, an empty, ``.``, ``..`` or ``.git`` path segment,
    a path segment with a leading dash, the scp form with host ``file``, an IPv6
    host, a port outside 1 to 65535 or with a leading zero, and any other scheme (``file``,
    ``ext``, ``ftp``) give ``None``. One trailing newline is tolerated (it is how git prints).
    """
    text = url[:-1] if url.endswith("\n") else url
    if not text or len(text) > MAX_REMOTE or not text.isascii() or text.startswith("-"):
        return None
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in text) or "?" in text or "#" in text:
        return None
    if "://" in text:
        parsed = re.fullmatch(_URL, text)
        if parsed is None or parsed["scheme"] not in _DEFAULT_PORTS:
            return None
        host_port = parsed["authority"].rpartition("@")[2]
        host, colon, port = host_port.partition(":")
        if colon:
            if re.fullmatch(_PORT, port) is None or not 1 <= int(port) <= 65535:
                return None
            if int(port) == _DEFAULT_PORTS[parsed["scheme"]]:
                port = ""
        else:
            port = ""
        path = parsed["path"].removeprefix("/")
    else:
        scp = re.fullmatch(_SCP, text)
        if scp is None:
            return None
        if scp["host"].lower() == "file":  # ``file:path`` is a local path, not a host
            return None
        host, port, path = scp["host"], "", scp["path"].removeprefix("/")
    path = path.removesuffix("/").removesuffix(".git")
    return _finish(host, port, path)


def _finish(host: str, port: str, path: str) -> str | None:
    if re.fullmatch(_HOST, host) is None:
        return None
    segments = path.split("/")
    if not all(
        re.fullmatch(_PATH_SEGMENT, s) and s not in (".", "..", ".git") and not s.startswith("-")
        for s in segments
    ):
        return None
    repo_id = host.lower() + (f":{port}" if port else "") + "/" + path
    return repo_id if re.fullmatch(grammars.REPO, repo_id) else None


# --- skill preflight --------------------------------------------------------------------

MANIFEST_CAP = 64 * 1024
MESSAGE_DIRS = 5  # directories named in the message; details.candidates keeps them all
_SKILL_DIR = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_PLUGIN_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"

SKILL_UNCHECKED = (
    "the skill name has no plugin: prefix, so it cannot be checked; a user or project skill "
    "also needs setting_sources to include its source"
)


@dataclass(frozen=True)
class SkillCheck:
    """The preflight result: the plugin directory holding the skill (``None`` for a bare name)."""

    skill: str
    found_in: Path | None
    warnings: tuple[Mapping[str, str], ...] = ()


def bundled_plugin_dir() -> Path | None:
    """The plugin directory shipped with ticket-create (``ticket_create/plugin`` in a wheel, else
    ``plugin/`` of a source checkout), or ``None`` when neither exists."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "plugin", here.parent.parent / "plugin"):
        if candidate.is_dir():
            return candidate
    return None


def plugin_dirs(config: Config) -> list[Path]:
    """The directories the preflight searches and the launch passes: bundled first, then config."""
    bundled = bundled_plugin_dir()
    return ([bundled] if bundled is not None else []) + list(config.plugin_dirs)


def preflight_skill(skill: str, dirs: Sequence[Path]) -> SkillCheck:
    """Find ``plugin:skill`` as ``skills/<skill>/SKILL.md`` in a directory whose manifest names
    ``plugin``; exit 12 ``skill_not_found`` listing every directory searched otherwise.

    A bare name cannot be checked: a ``skill_unchecked`` warning, no search. The plugin's name is
    the manifest's (``.claude-plugin/plugin.json``), never the directory's; a directory with no
    usable manifest never matches. ``SKILL.md`` must be a regular file, not a link.
    """
    plugin, sep, name = skill.partition(":")
    if not sep:
        return SkillCheck(skill, None, ({"code": "skill_unchecked", "message": SKILL_UNCHECKED},))
    wellformed = (
        re.fullmatch(_PLUGIN_NAME, plugin) is not None
        and re.fullmatch(_SKILL_DIR, name) is not None
    )
    if wellformed:
        for directory in dirs:
            if _manifest_name(directory) == plugin and _is_regular(
                directory / "skills" / name / "SKILL.md"
            ):
                return SkillCheck(skill, directory)
    searched = [str(d) for d in dirs]
    listing = ", ".join(searched[:MESSAGE_DIRS]) if searched else "(no plugin directories)"
    if len(searched) > MESSAGE_DIRS:
        listing += f" and {len(searched) - MESSAGE_DIRS} more"
    raise CliError(
        "skill_not_found",
        f"skill {skill!r} was not found; searched: {listing}",
        details={"candidates": [s[:MAX_CANDIDATE] for s in searched][:MAX_CANDIDATES]},
    )


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _manifest_name(directory: Path) -> str | None:
    got = artifact.read_json(directory / ".claude-plugin" / "plugin.json", cap=MANIFEST_CAP)
    if isinstance(got, artifact.Failure) or not isinstance(got.value, dict):
        return None
    name = got.value.get("name")
    return name if isinstance(name, str) else None


# --- templates -------------------------------------------------------------------------

_BASE_NAME = r"[A-Za-z0-9._-]{1,128}"
DEFAULT_TEMPLATE = "default"


@dataclass(frozen=True)
class TemplateCheck:
    """One configured template: its key (a type name or ``default``), its path and what is wrong."""

    name: str
    path: Path
    problem: (
        str | None
    )  # None, or bad_base_name, missing, symlink, not_regular, not_owned, unreadable

    def error(self) -> CliError:
        key = f"templates.{self.name}"[:256]
        return CliError(
            "invalid_config",
            f"{key}: the template file is not usable ({self.problem})",
            reason="invalid_config",
            details={"config_key": key},
        )


def inspect_template(name: str, path: Path) -> TemplateCheck:
    """Existence and kind only (one ``lstat``, a link is refused); the content is read later by the
    strict reader."""

    def result(problem: str | None) -> TemplateCheck:
        return TemplateCheck(name, path, problem)

    if path.name in (".", "..") or re.fullmatch(_BASE_NAME, path.name) is None:
        return result("bad_base_name")
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return result("missing")
    except OSError:
        return result("unreadable")
    if stat.S_ISLNK(st.st_mode):
        return result("symlink")
    if not stat.S_ISREG(st.st_mode):
        return result("not_regular")
    if st.st_uid != os.geteuid():
        return result("not_owned")
    if not os.access(path, os.R_OK):
        return result("unreadable")
    return result(None)


def check_all_templates(config: Config) -> list[TemplateCheck]:
    """Every configured template, in config order (what ``validate`` reports)."""
    return [inspect_template(name, path) for name, path in config.templates.items()]


def check_template(config: Config, type: str | None) -> TemplateCheck | None:
    """The template that applies (the fixed type's, else ``default``), checked; ``None`` when none
    is configured. A configured template that is not usable is exit 2 ``invalid_config``."""
    for name in (type, DEFAULT_TEMPLATE):
        if name is not None and name in config.templates:
            checked = inspect_template(name, config.templates[name])
            if checked.problem is not None:
                raise checked.error()
            return checked
    return None
