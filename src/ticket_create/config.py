"""Load and validate the ticket-create config.

Layers, lowest to highest (docs/interface.md, Configuration): defaults, the
global config (``config.yaml`` plus ``config.d/*.yaml`` drop-ins merged in
lexical order), the environment (a closed list of ``TICKET_CREATE_*``
variables), the ``repos.<id>`` override, then flags.

``load_config`` reads and validates everything that does not depend on the
repo; ``LoadedConfig.resolve(repo)`` applies the repo override and returns the
effective ``Config``. Every failure is a ``ConfigError`` (exit 2
``invalid_config``) whose ``config_key`` names the offending key. Values read
from the environment are never echoed in a message.
"""

from __future__ import annotations

import math
import os
import pwd
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .grammars import REPO_MAX, TERM_PLACEMENT
from .slot import valid_type_name

MAX_CONFIG_BYTES = 1024 * 1024
MAX_DURATION_S = 100 * 365 * 86400.0

# Environment variable -> config key. Nothing else is ever read (decision D-26).
ENV_KEYS: Mapping[str, str] = {
    "TICKET_CREATE_MODE": "mode",
    "TICKET_CREATE_MODEL": "model",
    "TICKET_CREATE_TIMEOUT": "timeout",
    "TICKET_CREATE_DUPLICATES__ENABLED": "duplicates.enabled",
    "TICKET_CREATE_DUPLICATES__LIMIT": "duplicates.limit",
    "TICKET_CREATE_RETENTION__OPEN": "retention.open",
    "TICKET_CREATE_RETENTION__DONE": "retention.done",
}

# Keys a repos.<id> entry may set (and the keys a flag may override besides mode and timeout).
REPO_KEYS = (
    "skill",
    "templates",
    "sandbox",
    "setting_sources",
    "env_allowlist",
    "plugin_dirs",
    "permission_profile",
    "cwd",
    "model",
)
# Refused in a repos.<id> entry because they select a program or a credential destination.
REPO_FORBIDDEN = ("hooks", "ticketctl", "editor", "credential_env")
# ``placement`` and ``term_placement`` are flag keys and config keys, never repo keys: a repository-
# level setting must not choose where a session opens.
FLAG_KEYS = tuple(k for k in REPO_KEYS if k != "templates") + (
    "mode", "timeout", "placement", "term_placement",
)  # fmt: skip

HOOK_NAMES = ("pre-draft", "pre-create", "post-draft", "post-create")


class ConfigError(Exception):
    """An invalid config: exit 2 ``invalid_config`` with ``details.config_key``."""

    code = "invalid_config"

    def __init__(self, config_key: str, message: str) -> None:
        super().__init__(f"{config_key}: {message}")
        self.config_key = config_key
        self.message = message


@dataclass(frozen=True)
class Hook:
    cmd: str = field(repr=False)
    timeout_s: float
    async_run: bool = False


@dataclass(frozen=True)
class Hooks:
    pre_draft: tuple[Hook, ...] = ()
    pre_create: tuple[Hook, ...] = ()
    post_draft: tuple[Hook, ...] = ()
    post_create: tuple[Hook, ...] = ()


@dataclass(frozen=True)
class Project:
    repo: str | None = None
    default_type: str | None = None


@dataclass(frozen=True)
class Config:
    """The effective configuration after every layer."""

    me_name: str
    ticketctl_config: Path | None
    ticketctl_site: str | None
    skill: str
    mode: str
    placement: str
    term_placement: str | None
    model: str | None = field(repr=False)
    timeout_s: float | None
    cwd: str | None
    sandbox: str
    setting_sources: tuple[str, ...]
    permission_profile: Path | None
    env_allowlist: tuple[str, ...]
    credential_env: tuple[str, ...]
    plugin_dirs: tuple[Path, ...]
    templates: Mapping[str, Path]
    projects: Mapping[str, Project]
    duplicates_enabled: bool
    duplicates_limit: int
    prefetch_sprints: bool
    prefetch_epics: bool
    epic_type: str
    editor: str | None = field(repr=False)
    retention_open_s: float
    retention_done_s: float
    artifact_bytes: int
    title_chars: int
    hooks: Hooks = field(repr=False)


Validator = Callable[[Any, str], Any]


# --- validators ---------------------------------------------------------------


def _fail(key: str, message: str) -> ConfigError:
    return ConfigError(key, message)


def _utf8_ok(value: str) -> bool:
    """False for a string that cannot be encoded as UTF-8 (a lone surrogate)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _str(lo: int, hi: int, pattern: str | None = None, *, nullable: bool = False) -> Validator:

    def check(value: Any, key: str) -> str | None:
        if value is None and nullable:
            return None
        if not isinstance(value, str):
            raise _fail(key, "must be a string")
        if not lo <= len(value) <= hi:
            raise _fail(key, f"length must be {lo} to {hi}")
        if "\x00" in value:
            raise _fail(key, "must not contain a NUL character")
        if not _utf8_ok(value):
            raise _fail(key, "must be text that can be encoded as UTF-8")
        if pattern is not None and not re.fullmatch(pattern, value):
            raise _fail(key, "has an invalid format")
        return value

    return check


def _enum(*allowed: str, nullable: bool = False) -> Validator:
    def check(value: Any, key: str) -> str | None:
        if value is None and nullable:
            return None
        if isinstance(value, str) and value in allowed:
            return value
        hint = ""
        if isinstance(value, bool):
            hint = " (YAML reads a bare on, off, yes or no as a boolean: quote the value)"
        raise _fail(key, "must be one of " + ", ".join(allowed) + hint)

    return check


def _int(lo: int, hi: int) -> Validator:
    def check(value: Any, key: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _fail(key, "must be an integer")
        if not lo <= value <= hi:
            raise _fail(key, f"must be {lo} to {hi}")
        return value

    return check


def _bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(key, "must be true or false")
    return value


_DURATION = r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h|d)?"
_UNIT_S = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _seconds(value: Any, key: str, units: tuple[str, ...]) -> float:
    """A positive finite duration in seconds: a number, or a number with one of ``units``."""
    if isinstance(value, bool):
        raise _fail(key, "must be a duration")
    if isinstance(value, int):
        if not 0 < value <= MAX_DURATION_S:  # compared before float(): a huge int overflows it
            raise _fail(key, "must be a positive duration of at most 100 years")
        seconds = float(value)
    elif isinstance(value, float):
        seconds = value
    elif isinstance(value, str):
        m = re.fullmatch(_DURATION, value)
        if m is None:
            raise _fail(key, "must be a number of seconds or a number with " + ", ".join(units))
        unit = m.group(2) or "s"
        if unit not in units:
            raise _fail(key, "unit not allowed here; use " + ", ".join(units))
        number = float(m.group(1))
        seconds = number / 1000 if unit == "ms" else number * _UNIT_S[unit]
    else:
        raise _fail(key, "must be a duration")
    if not math.isfinite(seconds) or seconds <= 0 or seconds > MAX_DURATION_S:
        raise _fail(key, "must be a positive duration of at most 100 years")
    return seconds


def _duration(*units: str, nullable: bool = False) -> Validator:
    def check(value: Any, key: str) -> float | None:
        if value is None and nullable:
            return None
        return _seconds(value, key, units)

    return check


def _abs_path_value(value: Any, key: str) -> Path:
    if not isinstance(value, str):
        raise _fail(key, "must be an absolute path string")
    if not 2 <= len(value) <= 4096 or not value.startswith("/") or "\x00" in value or "\n" in value:
        raise _fail(key, "must be an absolute path")
    if not _utf8_ok(value):
        raise _fail(key, "must be text that can be encoded as UTF-8")
    if ".." in value.split("/"):
        raise _fail(key, "must not contain a .. component")
    return Path(value)


def _check_owned(path: Path, key: str, *, directory: bool) -> None:
    """When ``path`` exists it must be the right kind and owned by the current user.

    A missing path passes: whoever uses it checks again at use.
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _fail(key, f"cannot inspect the path: {exc.strerror}") from None
    if st.st_uid != os.geteuid():
        raise _fail(key, "the path is not owned by the current user")
    if directory and not stat.S_ISDIR(st.st_mode):
        raise _fail(key, "the path must be a directory")
    if not directory and not stat.S_ISREG(st.st_mode):
        raise _fail(key, "the path must be a regular file")


def _path(*, nullable: bool = False) -> Validator:
    def check(value: Any, key: str) -> Path | None:
        if value is None and nullable:
            return None
        return _abs_path_value(value, key)

    return check


def _list_of(item: Validator) -> Validator:
    def check(value: Any, key: str) -> tuple[Any, ...]:
        if not isinstance(value, list):
            raise _fail(key, "must be a list")
        out: list[Any] = []
        seen: set[Any] = set()
        for entry in value:
            normalized = item(entry, key)
            if normalized in seen:
                raise _fail(key, "must not repeat an entry")
            seen.add(normalized)
            out.append(normalized)
        return tuple(out)

    return check


def _plugin_dir(value: Any, key: str) -> Path:
    path = _abs_path_value(value, key)
    _check_owned(path, key, directory=True)
    return path


def _type_name(nullable: bool = False) -> Validator:
    def check(value: Any, key: str) -> str | None:
        if value is None and nullable:
            return None
        if (
            not isinstance(value, str)
            or not _utf8_ok(value)
            or not valid_type_name(value)
            or "\x00" in value
        ):
            raise _fail(key, "must be an issue type name")
        return value

    return check


def _templates(value: Any, key: str) -> dict[str, Path]:
    if not isinstance(value, dict):
        raise _fail(key, "must be a mapping of type name to a template path")
    out: dict[str, Path] = {}
    for name, raw in value.items():
        sub = f"{key}.{name}"
        _type_name()(name, sub)
        path = _abs_path_value(raw, sub)
        _check_owned(path, sub, directory=False)
        out[name] = path
    return out


_SITE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_REPO_ID = (
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?![.][.]?(?:/|$))[A-Za-z0-9._-]+)+"
)
_PROJECT_KEY = _SITE + r"/[A-Z][A-Z0-9_]*"
_repo_id = _str(1, REPO_MAX, _REPO_ID, nullable=True)


def _projects(value: Any, key: str) -> dict[str, Project]:
    if not isinstance(value, dict):
        raise _fail(key, "must be a mapping keyed by <site>/<KEY>")
    out: dict[str, Project] = {}
    for name, entry in value.items():
        sub = f"{key}.{name}"
        if not isinstance(name, str) or not re.fullmatch(_PROJECT_KEY, name):
            raise _fail(sub, "must be <site>/<PROJECT KEY>")
        if not isinstance(entry, dict):
            raise _fail(sub, "must be a mapping")
        for field_name in entry:
            if field_name not in ("repo", "default_type"):
                raise _fail(f"{sub}.{field_name}", "unknown key")
        out[name] = Project(
            repo=_repo_id(entry.get("repo"), f"{sub}.repo"),
            default_type=_type_name(nullable=True)(
                entry.get("default_type"), f"{sub}.default_type"
            ),
        )
    return out


_HOOK_TIMEOUT = r"([0-9]{1,9})(ms|s|m)?"


def _hook_timeout(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise _fail(key, "must be seconds (1 to 600) or a duration")
    if isinstance(value, int):
        if not 1 <= value <= 600:  # compared before float(): a huge int overflows it
            raise _fail(key, "must be 1 to 600 seconds")
        seconds = float(value)
    elif isinstance(value, str) and (m := re.fullmatch(_HOOK_TIMEOUT, value)):
        number = int(m.group(1))
        unit = m.group(2) or "s"
        seconds = number / 1000 if unit == "ms" else number * _UNIT_S[unit]
    else:
        raise _fail(key, "must be seconds (1 to 600) or a duration")
    if not 1 <= seconds <= 600:
        raise _fail(key, "must be 1 to 600 seconds")
    return seconds


def _hooks(value: Any, key: str) -> Hooks:
    if not isinstance(value, dict):
        raise _fail(key, "must be a mapping")
    parsed: dict[str, tuple[Hook, ...]] = {}
    for name, entries in value.items():
        sub = f"{key}.{name}"
        if name not in HOOK_NAMES:
            raise _fail(sub, "unknown hook; use " + ", ".join(HOOK_NAMES))
        if not isinstance(entries, list):
            raise _fail(sub, "must be a list")
        allowed = {"cmd", "timeout"} | ({"async"} if name.startswith("post-") else set())
        hooks: list[Hook] = []
        for i, entry in enumerate(entries):
            at = f"{sub}[{i}]"
            if not isinstance(entry, dict):
                raise _fail(at, "must be a mapping with a cmd")
            for extra in entry:
                if extra not in allowed:
                    raise _fail(f"{at}.{extra}", "unknown key")
            if "cmd" not in entry:
                raise _fail(f"{at}.cmd", "is required")
            cmd = _str(1, 4096)(entry["cmd"], f"{at}.cmd")
            timeout = _hook_timeout(entry.get("timeout", 30), f"{at}.timeout")
            run_async = entry.get("async", False)
            if not isinstance(run_async, bool):
                raise _fail(f"{at}.async", "must be true or false")
            hooks.append(Hook(cmd=cmd, timeout_s=timeout, async_run=run_async))
        parsed[name] = tuple(hooks)
    return Hooks(
        pre_draft=parsed.get("pre-draft", ()),
        pre_create=parsed.get("pre-create", ()),
        post_draft=parsed.get("post-draft", ()),
        post_create=parsed.get("post-create", ()),
    )


# No control characters (category Cc) and no leading "-": the model is passed as a flag value.
_MODEL = r"[^\x00-\x1f\x7f-\x9f-][^\x00-\x1f\x7f-\x9f]*"
_ENV_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
_SETTING_SOURCES = _list_of(_enum("user", "project", "local"))

# Names the session environment always sets or needs (ticket-create's fixed base list and the
# directories a probe is given): naming one in ``credential_env`` would strip it from the child.
_FIXED_ENV_NAMES = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ", "LC_ALL",
        "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
    }
)  # fmt: skip


def _credential_name(value: Any, key: str) -> str:
    name = _str(1, 128, _ENV_NAME)(value, key)
    assert name is not None
    if name in _FIXED_ENV_NAMES:
        raise _fail(key, "must not name a variable the session always needs")
    return name


VALIDATORS: dict[str, Validator] = {
    "me.name": _str(1, 256),
    "ticketctl.config": _path(nullable=True),
    "ticketctl.site": _str(1, 64, _SITE, nullable=True),
    "skill": _str(1, 128, r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"),
    "mode": _enum("interactive", "headless"),
    "placement": _enum("here", "window"),
    "term_placement": _str(1, 64, TERM_PLACEMENT, nullable=True),
    "model": _str(1, 128, _MODEL, nullable=True),
    "timeout": _duration("ms", "s", "m", nullable=True),
    "cwd": _enum("caller", "session-dir", nullable=True),
    "sandbox": _enum("required", "preferred", "off"),
    "setting_sources": _SETTING_SOURCES,
    "permission_profile": _path(nullable=True),
    "env_allowlist": _list_of(_str(1, 128, _ENV_NAME)),
    "credential_env": _list_of(_credential_name),
    "plugin_dirs": _list_of(_plugin_dir),
    "templates": _templates,
    "projects": _projects,
    "duplicates.enabled": _bool,
    "duplicates.limit": _int(1, 25),
    "prefetch.sprints": _bool,
    "prefetch.epics": _bool,
    "epic_type": _type_name(),
    "editor": _str(1, 1024, nullable=True),
    "retention.open": _duration("ms", "s", "m", "h", "d"),
    "retention.done": _duration("ms", "s", "m", "h", "d"),
    "limits.artifact_bytes": _int(4096, 1048576),
    "limits.title_chars": _int(1, 255),
    "hooks": _hooks,
}

SECTIONS = {
    "me": ("name",),
    "ticketctl": ("config", "site"),
    "duplicates": ("enabled", "limit"),
    "prefetch": ("sprints", "epics"),
    "retention": ("open", "done"),
    "limits": ("artifact_bytes", "title_chars"),
}

DEFAULTS: dict[str, Any] = {
    "me.name": None,  # the OS user, filled at resolve
    "ticketctl.config": None,
    "ticketctl.site": None,
    "skill": "ticket-create:draft-ticket",
    "mode": "interactive",
    "placement": "here",
    "term_placement": None,
    "model": None,
    "timeout": None,
    "cwd": None,
    "sandbox": "off",
    "setting_sources": (),
    "permission_profile": None,
    "env_allowlist": (),
    "credential_env": (),
    "plugin_dirs": (),
    "templates": {},
    "projects": {},
    "duplicates.enabled": True,
    "duplicates.limit": 10,
    "prefetch.sprints": True,
    "prefetch.epics": True,
    "epic_type": "Epic",
    "editor": None,
    "retention.open": 30 * 86400.0,
    "retention.done": 90 * 86400.0,
    "limits.artifact_bytes": 262144,
    "limits.title_chars": 255,
    "hooks": Hooks(),
}


# --- reading files ------------------------------------------------------------


class _Refused(yaml.YAMLError):
    """A YAML construct the config never allows; the message is fixed text."""


_YAML_INT = "tag:yaml.org,2002:int"
_YAML_FLOAT = "tag:yaml.org,2002:float"


class _Loader(yaml.SafeLoader):
    """Safe YAML for the config.

    No aliases (a 1 MiB file of nested aliases must not blow up later walks), no duplicate
    mapping keys, and integers and floats read as YAML 1.2 core: ``010``, ``0x10``, ``1_0`` and
    ``1:30`` stay strings instead of becoming 8, 16, 10 and 90.
    """

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise _Refused("YAML aliases are not allowed in the config")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
            seen: set[Any] = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=True)
                try:
                    if key in seen:
                        raise _fail(_safe_key(key), "duplicate key")
                    seen.add(key)
                except TypeError:
                    break  # unhashable: the base class reports it
        return super().construct_mapping(node, deep=deep)


def _construct_decimal_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int:
    return int(str(loader.construct_scalar(node)), 10)


_Loader.add_constructor(_YAML_INT, _construct_decimal_int)


def _safe_key(key: Any) -> str:
    if isinstance(key, str) and 0 < len(key) <= 128 and key.isprintable() and _utf8_ok(key):
        return key
    return "config"


_Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_YAML_INT, _YAML_FLOAT)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class _FullMatch:
    """A resolver pattern: PyYAML only calls ``match`` on it (the repo bans re's compile call)."""

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern

    def match(self, text: str) -> re.Match[str] | None:
        return re.fullmatch(self.pattern, text)


_Loader.add_implicit_resolver(
    _YAML_INT,
    _FullMatch(r"[-+]?[0-9]+"),
    list("-+0123456789"),
)
_Loader.add_implicit_resolver(
    _YAML_FLOAT,
    _FullMatch(
        r"(?:[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?"
        r"|[-+]?[0-9]+[eE][-+]?[0-9]+"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))"
    ),
    list("-+0123456789."),
)


def default_config_path(env: Mapping[str, str]) -> Path:
    """``$XDG_CONFIG_HOME/ticket-create/config.yaml``, else ``~/.config/...``."""
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = env.get("HOME")
        if not home or not os.path.isabs(home):  # a relative HOME would read from the cwd
            try:
                home = pwd.getpwuid(os.geteuid()).pw_dir
            except KeyError:
                raise _fail("config", "cannot find the home directory") from None
        base = Path(home) / ".config"
    return base / "ticket-create" / "config.yaml"


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read one config file. Errors use the key ``config`` and name the file in the message."""
    try:
        st = os.stat(path)
    except OSError as exc:
        raise _fail("config", f"cannot read {path}: {exc.strerror}") from None
    if not stat.S_ISREG(st.st_mode):
        raise _fail("config", f"{path} is not a regular file")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise _fail("config", f"cannot read {path}: {exc.strerror}") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise _fail("config", f"{path} is larger than 1 MiB")
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=_Loader)  # noqa: S506 (a SafeLoader)
    except UnicodeDecodeError:
        raise _fail("config", f"{path} is not valid UTF-8") from None
    except _Refused as exc:
        raise _fail("config", f"{path}: {exc.args[0]}") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise _fail("config", f"{path}: invalid YAML{where}") from None
    except ValueError:  # for example an integer with thousands of digits
        raise _fail("config", f"{path}: a YAML value is out of range") from None
    except RecursionError:
        raise _fail("config", f"{path}: config is nested too deeply") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _fail("config", f"{path} must contain a mapping at the top level")
    return data


def _deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# --- layers -------------------------------------------------------------------


def _validate_file(data: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Validate a merged config; return its dotted values and its repos overrides."""
    values: dict[str, Any] = {}
    repos: dict[str, dict[str, Any]] = {}
    for top, raw in data.items():
        top = str(top)
        if top in SECTIONS:
            if not isinstance(raw, dict):
                raise _fail(top, "must be a mapping")
            for sub, sv in raw.items():
                dotted = f"{top}.{sub}"
                if sub not in SECTIONS[top]:
                    raise _fail(dotted, "unknown key")
                values[dotted] = VALIDATORS[dotted](sv, dotted)
        elif top == "repos":
            repos = _validate_repos(raw)
        elif "." not in top and top in VALIDATORS:
            values[top] = VALIDATORS[top](raw, top)
        else:
            raise _fail(top, "unknown key")
    return values, repos


def _validate_repos(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise _fail("repos", "must be a mapping keyed by repo id")
    out: dict[str, dict[str, Any]] = {}
    for repo_id, entry in raw.items():
        if isinstance(repo_id, str) and len(repo_id) > REPO_MAX:  # never echo the long key
            raise _fail("repos", f"a repo id is at most {REPO_MAX} characters")
        base = f"repos.{repo_id}"
        if not isinstance(repo_id, str) or not re.fullmatch(_REPO_ID, repo_id):
            raise _fail(base, "must be a repo id such as host/path")
        if not isinstance(entry, dict):
            raise _fail(base, "must be a mapping")
        values: dict[str, Any] = {}
        for k, v in entry.items():
            key = f"{base}.{k}"
            if k in REPO_FORBIDDEN:
                raise _fail(
                    key,
                    "is never allowed in a per-repo override: a repository-level setting "
                    "must not select a program to run or a place to send credentials",
                )
            if k not in REPO_KEYS:
                raise _fail(key, "is not allowed in a per-repo override")
            values[k] = VALIDATORS[k](v, key)
        out[repo_id] = values
    return out


def _env_value(name: str, key: str, raw: str) -> Any:
    value: Any = raw
    if key == "duplicates.enabled":
        lowered = raw.lower()
        if lowered not in ("true", "false"):
            raise _fail(key, f"{name} must be true or false (value not shown)")
        value = lowered == "true"
    elif key == "duplicates.limit":
        if not re.fullmatch(r"[0-9]{1,6}", raw):
            raise _fail(key, f"{name} must be an integer (value not shown)")
        value = int(raw)
    try:
        return VALIDATORS[key](value, key)
    except ConfigError as exc:
        raise _fail(key, f"{name} is invalid: {exc.message} (value not shown)") from None


def _env_layer(env: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, key in ENV_KEYS.items():
        raw = env.get(name)
        if raw is not None:
            out[key] = _env_value(name, key, raw)
    return out


def _flag_layer(flags: Mapping[str, object] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (flags or {}).items():
        if key not in FLAG_KEYS:
            raise _fail(key, "is not a flag-settable key")
        if value is not None:
            out[key] = VALIDATORS[key](value, key)
    return out


def _os_user() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return "unknown"


@dataclass(frozen=True)
class LoadedConfig:
    """Everything validated except the repo choice; ``resolve`` applies it."""

    _file: Mapping[str, Any] = field(repr=False)
    _repos: Mapping[str, Mapping[str, Any]] = field(repr=False)
    _env: Mapping[str, Any] = field(repr=False)
    _flags: Mapping[str, Any] = field(repr=False)

    @property
    def repo_ids(self) -> tuple[str, ...]:
        """The ids of the ``repos.<id>`` overrides, in file order."""
        return tuple(self._repos)

    def resolve(self, repo: str | None = None) -> Config:
        """Defaults < global config < environment < ``repos.<repo>`` < flags."""
        v: dict[str, Any] = dict(DEFAULTS)
        v.update(self._file)
        v.update(self._env)
        override = self._repos.get(repo, {}) if repo is not None else {}
        for k, val in override.items():
            if k == "templates":
                v[k] = {**v[k], **val}  # same-key global entries are replaced
            else:
                v[k] = val
        v.update(self._flags)
        return Config(
            me_name=v["me.name"] or _os_user(),
            ticketctl_config=v["ticketctl.config"],
            ticketctl_site=v["ticketctl.site"],
            skill=v["skill"],
            mode=v["mode"],
            placement=v["placement"],
            term_placement=v["term_placement"],
            model=v["model"],
            timeout_s=v["timeout"],
            cwd=v["cwd"],
            sandbox=v["sandbox"],
            setting_sources=tuple(v["setting_sources"]),
            permission_profile=v["permission_profile"],
            env_allowlist=tuple(v["env_allowlist"]),
            credential_env=tuple(v["credential_env"]),
            plugin_dirs=tuple(v["plugin_dirs"]),
            templates=dict(v["templates"]),
            projects=dict(v["projects"]),
            duplicates_enabled=v["duplicates.enabled"],
            duplicates_limit=v["duplicates.limit"],
            prefetch_sprints=v["prefetch.sprints"],
            prefetch_epics=v["prefetch.epics"],
            epic_type=v["epic_type"],
            editor=v["editor"],
            retention_open_s=v["retention.open"],
            retention_done_s=v["retention.done"],
            artifact_bytes=v["limits.artifact_bytes"],
            title_chars=v["limits.title_chars"],
            hooks=v["hooks"],
        )


def _present(path: Path) -> bool:
    """Whether ``path`` exists (a dangling symlink does). Only ENOENT means absent."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _fail("config", f"cannot inspect {path}: {exc.strerror}") from None
    return True


def _dropin_names(dropins: Path) -> list[str]:
    try:
        if not stat.S_ISDIR(os.stat(dropins).st_mode):
            raise _fail("config", f"{dropins} is not a directory")
        entries = os.listdir(dropins)
    except OSError as exc:
        raise _fail("config", f"cannot read {dropins}: {exc.strerror}") from None
    names: list[str] = []
    for name in entries:
        if not name.endswith(".yaml") or name.startswith("."):
            continue
        try:
            is_file = stat.S_ISREG(os.stat(dropins / name).st_mode)
        except FileNotFoundError:
            continue  # a dangling symlink is not a drop-in
        except OSError as exc:
            raise _fail("config", f"cannot inspect {dropins / name}: {exc.strerror}") from None
        if is_file:
            names.append(name)
    return sorted(names)


def load_config(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    flags: Mapping[str, object] | None = None,
) -> LoadedConfig:
    """Read the config files, the environment layer and the flags; validate all of it.

    ``config_path`` (the ``--config`` flag) replaces ``config.yaml`` and, by design,
    disables the ``config.d`` drop-ins; a missing explicit file is an error while a
    missing default file is not. ``flags`` maps a key from ``FLAG_KEYS`` to a value
    (``None`` means the flag was not given).
    """
    env = os.environ if env is None else env
    try:
        merged: dict[str, Any] = {}
        if config_path is not None:
            merged = _read_yaml(config_path)
        else:
            main = default_config_path(env)
            if _present(main):
                merged = _read_yaml(main)
            dropins = main.parent / "config.d"
            if _present(dropins):
                for name in _dropin_names(dropins):
                    merged = _deep_merge(merged, _read_yaml(dropins / name))
        values, repos = _validate_file(merged)
    except RecursionError:
        raise _fail("config", "config is nested too deeply") from None
    return LoadedConfig(values, repos, _env_layer(env), _flag_layer(flags))


# --- credential helper ---------------------------------------------------------


def scrub_credential_env(env: Mapping[str, str], credential_env: Iterable[str]) -> dict[str, str]:
    """A copy of ``env`` without exactly the names in ``credential_env``.

    The environment passed to hooks and to the editor (D-27). Hooks (#28) and the
    editor (#30) call this; nothing else is removed and the input is not changed.
    """
    if isinstance(credential_env, str | bytes):
        raise TypeError("credential_env must be a collection of names, not a string")
    drop = frozenset(credential_env)
    return {k: v for k, v in env.items() if k not in drop}
