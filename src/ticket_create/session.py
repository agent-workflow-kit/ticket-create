"""The draft session launch (interface: Session launch, Draft order steps 5 to 7).

Public API:

    Launch / Launch.from_config(...)     the validated values of one launch
    build_argv(launch, ...)              the ``agent-spawn launch`` argument vector
    session_env(env, ...)                the explicit environment agent-spawn runs with
    kind_check(launch, spawn)            ``launch --dry-run --json``: the kind and its signals
    result_path(paths, draft_id)         a private placeholder under ``results/`` (context manager)
    launch(launch, spawn, paths, ...)    run the launch and map its result -> Launched
    show_last_run(spawn, agent_id, ...)  the last final run of ``agent-spawn show`` -> Run

``build_argv`` checks every value against its grammar (a configured value is checked again, because
the config file may have changed since it was loaded). Untrusted or agent-written text never
reaches the argument vector or the environment: the prompt travels as a file path, and the
result of the run comes back as data in a file.

``launch`` returns a :class:`Launched` for every run that ended in the session phase (the
Session outcomes table is mapped to draft statuses by the caller, issue #26). A launch that ended
before a session existed, a launcher ended by a signal or a timeout, and an unreadable result raise
:class:`LaunchError` (a ``CliError``) whose ``no_run`` says whether the caller may delete a new
draft's row (the pre-run error rule of the Draft order) and whose ``agent_id`` names an agent
record the launch made (to tear down).

The result is read from the ``--result-file`` through the strict reader, with a size cap; a
missing or unreadable file, a file with ``dry_run`` or ``run: null`` or a symlink put in its place
is unusable, and the last final run of ``agent-spawn show`` is read instead.
"""

from __future__ import annotations

import math
import os
import re
import secrets
import signal
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any, Final, Literal

from . import artifact, drafts, gateway, grammars, resolve, siblings
from .config import Config, scrub_credential_env
from .errors import CliError, usage_error
from .gate import AGENT_KIND, AgentLookupError, AgentSpawn, lookup_agent
from .runtime import normalize_actor_name
from .sanitize import sanitize
from .state import StateError, StatePaths
from .terminal import Tty, terminal_session

__all__ = [
    "BASE_ENV_NAMES",
    "AgentReport",
    "Launch",
    "LaunchError",
    "NoEndedRun",
    "Launched",
    "KindCheck",
    "ReportArtifact",
    "Run",
    "build_argv",
    "build_resume_argv",
    "default_actor",
    "kind_check",
    "kind_check_resume",
    "launch",
    "result_path",
    "session_env",
    "show_last_run",
]

BASE_ENV_NAMES: Final = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ", "LC_ALL")
"""The fixed part of ``--env-allowlist-only`` (the interface's Session launch table)."""

RESULT_CAP: Final = 1024 * 1024
"""Largest result file read (the strict reader's cap)."""
KIND_CHECK_TIMEOUT: Final = 60.0
KIND_CHECK_OUTPUT: Final = 1024 * 1024
HEADLESS_DEFAULT_BOUND: Final = 4 * 3600.0
"""How long a headless launch is waited for when no ``timeout`` is configured (the kind's own
headless limit ends the run sooner; this only stops a hung agent-spawn from waiting forever)."""
WAIT_GRACE: Final = 300.0
"""Seconds added to the configured ``timeout``: agent-spawn needs time to end the run itself."""
FORWARD_GRACE: Final = 10.0
"""Seconds an interactive launch gets after a bound ran out before its group is ended."""
MAX_TEXT: Final = 256
_POLL: Final = 0.1

_OUTCOME_EXITS: Final = frozenset({0, 13, 14, 15, 16, 17, 18})
"""Exits whose launch produced a run (agent-spawn's outcome codes; 11 and 12 only with a phase)."""
_OUTCOMES: Final = frozenset(
    {
        "done", "blocked", "needs-input", "failed", "exited-unreported", "killed", "timeout",
        "lost", "not-started", "vetoed", "escalated",
    }
)  # fmt: skip
WINDOW_UNAVAILABLE: Final = (
    "the window could not be opened: window placement needs tmux (3.2 or newer) and termctl; "
    "use --placement here or --mode headless"
)
_SIGNAL_EXITS: Final = frozenset({129, 130, 143})
_SESSION_EXITS: Final = frozenset({0, 14, 15, 16, 17, 18}) | _SIGNAL_EXITS
"""Exits after which a session may exist: never a pre-run error."""
_REPORT_STATUSES: Final = frozenset({"done", "blocked", "needs-input", "failed"})
_WORD: Final = r"[a-z][a-z0-9_-]{0,63}"
_ENV_NAME: Final = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
_MODEL: Final = r"[^\x00-\x1f\x7f-\x9f-][^\x00-\x1f\x7f-\x9f]{0,127}"
_HEX32: Final = r"[0-9a-f]{32}"
_SHA256: Final = r"[0-9a-f]{64}"
_SANDBOX: Final = frozenset({"required", "preferred", "off"})
_SETTING_SOURCES: Final = frozenset({"user", "project", "local"})
_PATH_MAX: Final = 4096
_MAX_DURATION_S: Final = 36500 * 86400

Mode = Literal["interactive", "headless"]


# --- the values of one launch ------------------------------------------------------------


@dataclass(frozen=True)
class Launch:
    """Everything ``agent-spawn launch`` is given, as the caller resolved it.

    ``cwd`` is the configured ``cwd`` (``caller``, ``session-dir`` or ``None``); ``caller_cwd`` is
    the directory ``caller`` stands for. ``env_allowlist`` is the configured names only: the fixed
    base list is added by :func:`build_argv`. ``actor`` is the final actor string.
    """

    draft_id: str
    mode: str
    skill: str
    plugin_dirs: tuple[Path, ...]
    prompt_file: Path
    profile: Path
    sandbox: str
    setting_sources: tuple[str, ...]
    env_allowlist: tuple[str, ...]
    actor: str
    input_file: Path | None = None
    repo: str | None = None
    cwd: str | None = None
    caller_cwd: Path | None = None
    model: str | None = None
    timeout_s: float | None = None
    decision_ids: tuple[str, ...] = ()
    placement: str = "here"
    term_placement: str | None = None

    @property
    def windowed(self) -> bool:
        """True for an interactive run in a window: no terminal of the caller is used."""
        return self.mode == "interactive" and self.placement == "window"

    @classmethod
    def from_config(
        cls,
        config: Config,
        *,
        draft_id: str,
        mode: str,
        prompt_file: Path,
        input_file: Path | None = None,
        repo: str | None = None,
        actor: str | None = None,
        caller_cwd: Path | None = None,
        decision_ids: Sequence[str] = (),
        placement: str = "here",
        term_placement: str | None = None,
    ) -> Launch:
        """The launch the effective ``config`` describes.

        ``actor`` is an explicit ``--actor``; the default is ``human:<user>`` (from ``me.name``)
        for an interactive launch and ``auto:ticket-create`` for a headless one.
        """
        profile = resolve.permission_profile(config)
        if profile is None:
            raise CliError(
                "invalid_config",
                "permission_profile: no profile was configured and the bundled one is missing",
                reason="invalid_config",
                details={"config_key": "permission_profile"},
            )
        if actor is None:
            actor = default_actor(config, mode)
        return cls(
            draft_id=draft_id,
            mode=mode,
            skill=config.skill,
            plugin_dirs=tuple(resolve.plugin_dirs(config)),
            prompt_file=prompt_file,
            profile=profile,
            sandbox=config.sandbox,
            setting_sources=config.setting_sources,
            env_allowlist=config.env_allowlist,
            actor=actor,
            input_file=input_file,
            repo=repo,
            cwd=config.cwd,
            caller_cwd=caller_cwd,
            model=config.model,
            timeout_s=config.timeout_s,
            decision_ids=tuple(decision_ids),
            placement=placement,
            term_placement=term_placement,
        )


def default_actor(config: Config, mode: str, *, human_present: bool = True) -> str:
    """The actor of a launch without ``--actor``: ``human:<user>`` interactive, else
    ``auto:ticket-create``. An interactive run in a window whose caller has no terminal passes
    ``human_present=False``: a caller that cannot be asked is not a human at the keyboard."""
    if mode == "interactive" and human_present:
        return f"human:{normalize_actor_name(config.me_name)}"
    return "auto:ticket-create"


def _config_error(key: str, why: str) -> CliError:
    return CliError(
        "invalid_config", f"{key}: {why}", reason="invalid_config", details={"config_key": key}
    )


def _abs_path(value: object, key: str) -> str:
    """An absolute path that is safe as one argument (never a flag, no NUL or newline)."""
    text = os.fspath(value) if isinstance(value, os.PathLike) else value  # type: ignore[arg-type]
    if (
        not isinstance(text, str)
        or not 2 <= len(text) <= _PATH_MAX
        or not text.startswith("/")
        or any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in text)
        or ".." in text.split("/")
    ):
        raise _config_error(key, "must be an absolute path")
    return text


def _word(value: str, key: str, allowed: frozenset[str]) -> str:
    if value not in allowed:
        raise _config_error(key, "is not one of the allowed values")
    return value


def _duration(seconds: float) -> str:
    """``timeout_s`` as a duration token (``90s``, or ``1500ms`` when it has a fraction)."""
    if (
        isinstance(seconds, bool)
        or not math.isfinite(seconds)
        or not 0 < seconds <= _MAX_DURATION_S
    ):
        raise _config_error("timeout", "must be a positive duration")
    if float(seconds).is_integer():
        return f"{int(seconds)}s"
    millis = round(seconds * 1000)
    if millis < 1:
        raise _config_error("timeout", "must be at least one millisecond")
    return f"{millis}ms"


def env_names(launch: Launch) -> list[str]:
    """The ``--env-allowlist-only`` names: the fixed base list, then the configured ones."""
    names: list[str] = []
    for name in (*BASE_ENV_NAMES, *launch.env_allowlist):
        if not isinstance(name, str) or not re.fullmatch(_ENV_NAME, name):
            raise _config_error("env_allowlist", "holds a name that is not a variable name")
        if name not in names:
            names.append(name)
    return names


def _placement_argv(launch: Launch) -> list[str]:
    """The placement flags of an interactive launch or resume.

    ``here`` is the caller's terminal (agent-spawn implies ``--wait``); ``window`` opens a tmux
    window, so ``--wait`` is passed and the optional termctl placement name follows. Both values
    are checked here, whatever the caller did: only two fixed words and a name that passes the
    flag grammar ever reach the argument vector.
    """
    if launch.placement not in ("here", "window"):
        raise ValueError("the placement is here or window")
    term = launch.term_placement
    if term is not None and (
        launch.placement != "window" or not re.fullmatch(grammars.TERM_PLACEMENT, term)
    ):
        raise ValueError("the term placement is a name and needs the placement window")
    if launch.placement == "here":
        return ["--placement", "here"]
    return [
        "--placement",
        "window",
        "--wait",
        *([] if term is None else ["--term-placement", term]),
    ]


def build_argv(
    launch: Launch, *, result_file: Path | None = None, dry_run: bool = False
) -> list[str]:
    """The argument vector after the program name: ``launch`` and the flags of the interface table.

    Every flag is passed on every call. ``dry_run`` (the kind check) adds ``--dry-run`` and
    refuses a result file. Never passed: ``--ephemeral``, ``--wait-timeout``, ``--yes``,
    ``--force`` and ``--override-escalation``.
    """
    if dry_run and result_file is not None:
        raise ValueError("the kind check passes no --result-file")
    if not dry_run and result_file is None:
        raise ValueError("a launch needs a --result-file")
    if not re.fullmatch(_HEX32, launch.draft_id):
        raise ValueError("the draft id is not 32 lowercase hex characters")
    if launch.mode not in ("interactive", "headless"):
        raise ValueError("the mode is interactive or headless")
    headless = launch.mode == "headless"

    if not re.fullmatch(grammars.SKILL, launch.skill):
        raise _config_error("skill", "is not a valid skill name")
    argv = ["launch", "--kind", AGENT_KIND, "--mode", launch.mode]
    argv += ["--wait"] if headless else _placement_argv(launch)
    argv += ["--skill", launch.skill]
    for directory in launch.plugin_dirs:
        argv += ["--plugin-dir", _abs_path(directory, "plugin_dirs")]
    argv += ["--prompt-file", _abs_path(launch.prompt_file, "prompt_file")]
    if launch.input_file is not None:
        argv += ["--input-file", _abs_path(launch.input_file, "input_file")]
    if launch.repo is not None:
        if not grammars.is_repo_id(launch.repo):
            raise ValueError(f"the repo is not a repo id of at most {grammars.REPO_MAX} characters")
        argv += ["--repo", launch.repo]
    argv += ["--worktree", "none"]
    cwd = _cwd_value(launch, headless)
    if cwd is not None:
        argv += ["--cwd", cwd]
    argv += ["--permission-profile", _abs_path(launch.profile, "permission_profile")]
    argv += ["--sandbox", _word(launch.sandbox, "sandbox", _SANDBOX)]
    sources = [_word(s, "setting_sources", _SETTING_SOURCES) for s in launch.setting_sources]
    argv += ["--setting-sources", ",".join(sources)]
    for name in env_names(launch):
        argv += ["--env-allowlist-only", name]
    if launch.model is not None:
        if not re.fullmatch(_MODEL, launch.model):
            raise _config_error("model", "is not a valid model name")
        argv += ["--model", launch.model]
    if launch.timeout_s is not None:
        argv += ["--timeout", _duration(launch.timeout_s)]
    if headless:
        argv += ["--no-implicit-done"]
    argv += ["--no-promote"]
    labels = ["owner=ticket-create", f"draft={launch.draft_id}"]
    if launch.repo is not None:
        labels.append(f"repo={launch.repo}")
    for label in labels:
        argv += ["--label", label]
    if len(launch.decision_ids) > grammars.MAX_DECISION_IDS:
        raise ValueError("too many decision ids")
    for decision in launch.decision_ids:
        if not isinstance(decision, str) or not re.fullmatch(grammars.DECISION_ID, decision):
            raise ValueError("a decision id is not valid")
        argv += ["--decision-id", decision]
    if not re.fullmatch(grammars.ACTOR, launch.actor):
        raise ValueError("the actor is not valid")
    argv += ["--actor", launch.actor]
    if result_file is not None:
        argv += ["--result-file", _abs_path(result_file, "result_file")]
    if dry_run:
        argv += ["--dry-run"]
    argv += ["--json"]
    return argv


def build_resume_argv(
    launch: Launch, agent_id: str, *, result_file: Path | None = None, dry_run: bool = False
) -> list[str]:
    """The argument vector after the program name of ``agent-spawn resume AGENT_ID`` (the Resume
    flags of the Continue order). Every safety flag is passed every time, so it never depends on
    what the agent carried over. Never passed: ``--repo``, a worktree flag, ``--kind``,
    ``--skill``, ``--label``, ``--input-file`` (a resume passes no input) and ``--ephemeral``.
    """
    if dry_run and result_file is not None:
        raise ValueError("the resume check passes no --result-file")
    if not dry_run and result_file is None:
        raise ValueError("a resume needs a --result-file")
    if not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
        raise ValueError("the agent id is not valid")
    if launch.mode not in ("interactive", "headless"):
        raise ValueError("the mode is interactive or headless")
    headless = launch.mode == "headless"
    argv = ["resume", agent_id, "--mode", launch.mode]
    argv += ["--no-implicit-done", "--wait"] if headless else _placement_argv(launch)
    argv += ["--prompt-file", _abs_path(launch.prompt_file, "prompt_file")]
    if result_file is not None:
        argv += ["--result-file", _abs_path(result_file, "result_file")]
    argv += ["--permission-profile", _abs_path(launch.profile, "permission_profile")]
    argv += ["--sandbox", _word(launch.sandbox, "sandbox", _SANDBOX)]
    sources = [_word(s, "setting_sources", _SETTING_SOURCES) for s in launch.setting_sources]
    argv += ["--setting-sources", ",".join(sources)]
    for name in env_names(launch):
        argv += ["--env-allowlist-only", name]
    for directory in launch.plugin_dirs:
        argv += ["--plugin-dir", _abs_path(directory, "plugin_dirs")]
    argv += ["--no-promote"]
    if not re.fullmatch(grammars.ACTOR, launch.actor):
        raise ValueError("the actor is not valid")
    argv += ["--actor", launch.actor]
    if len(launch.decision_ids) > grammars.MAX_DECISION_IDS:
        raise ValueError("too many decision ids")
    for decision in launch.decision_ids:
        if not isinstance(decision, str) or not re.fullmatch(grammars.DECISION_ID, decision):
            raise ValueError("a decision id is not valid")
        argv += ["--decision-id", decision]
    if launch.model is not None:
        if not re.fullmatch(_MODEL, launch.model):
            raise _config_error("model", "is not a valid model name")
        argv += ["--model", launch.model]
    if launch.timeout_s is not None:
        argv += ["--timeout", _duration(launch.timeout_s)]
    if dry_run:
        argv += ["--dry-run"]
    argv += ["--json"]
    return argv


def _cwd_value(launch: Launch, headless: bool) -> str | None:
    """``--cwd``: config ``cwd`` wins; else nothing (interactive) or ``session-dir`` (headless)."""
    choice = launch.cwd
    if choice is None:
        return "session-dir" if headless else None
    if choice == "session-dir":
        return "session-dir"
    if choice == "caller":
        if launch.caller_cwd is None:
            raise ValueError("cwd caller needs the caller's directory")
        return _abs_path(launch.caller_cwd, "cwd")
    raise _config_error("cwd", "is caller or session-dir")


def session_env(
    env: Mapping[str, str], *, extra_names: Sequence[str] = (), credential_env: Sequence[str] = ()
) -> dict[str, str]:
    """The environment agent-spawn runs with.

    The sibling probe's short list (``siblings.child_env``), the fixed base names and the
    configured names, each only when set, then without the names in ``credential_env``. Nothing
    else is copied; claude-session decides what reaches the session (``--env-allowlist-only``).
    """
    out = siblings.child_env(env)
    for name in (*BASE_ENV_NAMES, *extra_names):
        if re.fullmatch(_ENV_NAME, name) and name in env:
            out[name] = env[name]
    return scrub_credential_env(out, credential_env)


# --- typed results -------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportArtifact:
    name: str
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class AgentReport:
    """A run's report. ``summary`` and ``reason`` are untrusted text written by the session."""

    status: str
    implicit: bool
    summary: str | None
    reason: str | None
    artifact: ReportArtifact | None


@dataclass(frozen=True)
class Run:
    """The last final run: the fields the Session outcomes table reads."""

    outcome: str
    end_reason: str
    phase: str
    exit_code: int
    first_working_at: str | None
    report: AgentReport | None
    message: str | None = None
    mode: str | None = None
    """``interactive`` or ``headless``, from the run's record in ``agent-spawn show`` (a run
    read from a launch result carries ``None``)."""
    number: int | None = None
    """The run's number in ``agent-spawn show`` (``None`` for a run read from a result)."""


@dataclass(frozen=True)
class Launched:
    """A launch that produced a run that ended in the session phase.

    ``exit_code`` is agent-spawn's own exit (the run's outcome code) and ``None`` when the run
    was read from ``agent-spawn show`` after the launcher itself was lost. ``source`` says where
    the run came from. ``forwarded_signal`` is the SIGTERM or SIGHUP that arrived during an
    interactive launch and was passed on to agent-spawn, else ``None``.
    """

    agent_id: str
    run: Run
    exit_code: int | None
    source: Literal["result_file", "show"]
    forwarded_signal: int | None = None


class LaunchError(CliError):
    """A launch that gave no usable run.

    ``no_run`` is True when agent-spawn ended before a session existed (the pre-run error rule:
    the caller deletes a new draft's row and tears down ``agent_id`` when there is one); False
    when a session may exist (a signal, a timeout or an unreadable result: the draft stays
    ``drafting``, an orphan, and ``agent_id`` is the agent if one is known).
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        no_run: bool,
        agent_id: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, reason=reason, details=details)
        self.no_run = no_run
        self.agent_id = agent_id


class NoEndedRun(LaunchError):
    """``agent-spawn show`` lists no run, or only one that has not ended (an unreadable run is a
    plain :class:`LaunchError`)."""


@dataclass(frozen=True)
class KindCheck:
    """A passed kind check; ``warnings`` is ``mcp_inherited`` when the plan inherits MCP."""

    warnings: tuple[Mapping[str, str], ...] = ()


MCP_INHERITED: Final = (
    "the draft-ticket kind inherits MCP servers, so a connector can write tickets; "
    "the bundled permission profile denies mcp__*"
)


# --- reading what agent-spawn says ---------------------------------------------------------


def _clean(text: object, limit: int = MAX_TEXT) -> str | None:
    return sanitize(text)[:limit] if isinstance(text, str) else None


def _lower_error(envelope: Mapping[str, Any]) -> dict[str, str]:
    """A small, sanitized summary of an error envelope (never the verbatim lower error)."""
    out: dict[str, str] = {}
    for key in ("code", "message", "reason"):
        text = _clean(envelope.get(key))
        if text:
            out[key] = text
    return out


def _agent_id(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(drafts.AGENT_ID_RE, value):
        return value
    return None


def _read_result_file(path: Path) -> Mapping[str, Any] | None:
    """The result document, or ``None`` when the file is missing, a link, not a regular file,
    over the cap or not strict JSON (all read the same: unusable)."""
    read = artifact.read_json(path, cap=RESULT_CAP)
    if isinstance(read, artifact.Failure) or not isinstance(read.value, dict):
        return None
    return read.value  # pyright: ignore[reportUnknownVariableType]


def _parse_stdout(text: str) -> Mapping[str, Any] | None:
    try:
        return gateway.parse_sibling_json(text)
    except gateway.SiblingOutputError:
        return None


def _report(value: object) -> AgentReport | None | Literal[False]:
    """``None`` for a null report, ``False`` for one that is malformed."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return False
    status, implicit = value.get("status"), value.get("implicit")  # pyright: ignore[reportUnknownMemberType]
    if status not in _REPORT_STATUSES or type(implicit) is not bool:
        return False
    texts: list[str | None] = []
    for key in ("summary", "reason"):
        item = value.get(key)  # pyright: ignore[reportUnknownMemberType]
        if item is not None and not isinstance(item, str):
            return False
        texts.append(item)
    art = value.get("artifact")  # pyright: ignore[reportUnknownMemberType]
    reported: ReportArtifact | None = None
    if art is not None:
        if not isinstance(art, dict):
            return False
        name, path = art.get("name"), art.get("path")  # pyright: ignore[reportUnknownMemberType]
        sha, size = art.get("sha256"), art.get("size")  # pyright: ignore[reportUnknownMemberType]
        if not (
            isinstance(name, str)
            and isinstance(path, str)
            and isinstance(sha, str)
            and re.fullmatch(_SHA256, sha)
            and type(size) is int
            and size >= 0
        ):
            return False
        reported = ReportArtifact(name, path, sha, size)
    return AgentReport(status, implicit, texts[0], texts[1], reported)  # pyright: ignore[reportArgumentType]


def _run(value: object, first_working_at: object = None) -> Run | None:
    """One outcome object as a :class:`Run`; ``None`` when it is not usable."""
    if not isinstance(value, dict):
        return None
    outcome, end_reason = value.get("outcome"), value.get("end_reason")  # pyright: ignore[reportUnknownMemberType]
    phase, exit_code = value.get("phase"), value.get("exit_code")  # pyright: ignore[reportUnknownMemberType]
    if (
        outcome not in _OUTCOMES
        or not isinstance(end_reason, str)
        or not re.fullmatch(_WORD, end_reason)
        or phase not in ("launch", "session")
        or type(exit_code) is not int
    ):
        return None
    report = _report(value.get("report"))  # pyright: ignore[reportUnknownMemberType]
    if report is False:
        return None
    reached = first_working_at if first_working_at is not None else value.get("first_working_at")  # pyright: ignore[reportUnknownMemberType]
    return Run(
        outcome=outcome,
        end_reason=end_reason,
        phase=phase,
        exit_code=exit_code,
        first_working_at=reached if isinstance(reached, str) else None,
        report=report,
        message=_clean(value.get("message"), 1024),  # pyright: ignore[reportUnknownMemberType]
    )


def _pre_run_error(
    exit_code: int | None,
    envelope: Mapping[str, Any] | None,
    agent_id: str | None,
    *,
    escalated: bool = False,
    lower: Mapping[str, str] | None = None,
    no_run: bool | None = None,
    window: bool = False,
) -> LaunchError:
    """The pre-run error table: exit 11 vetoed, exit 13 (or an escalation) escalated, else
    ``lower_failed``. ``details`` carry ``hook`` and ``lower_error`` only.

    ``no_run`` is true only for an exit that cannot come after a session started: not 0, not a
    run outcome (14 to 18) and not an end by a signal (129, 130, 143). A caller that knows better
    (the kind check never starts a session) passes it.

    ``window`` says the launch asked for a window: an error that names termctl as the failing tool
    (a missing or old tmux, no server, a refused placement) is then one fixed ``lower_failed``
    that names the other ways to run, with none of the lower tools' text."""
    if no_run is None:
        no_run = exit_code is not None and exit_code not in _SESSION_EXITS
    if window and exit_code not in (11, 13) and not escalated and _names_termctl(envelope):
        return LaunchError(
            "lower_failed", WINDOW_UNAVAILABLE, no_run=no_run, agent_id=agent_id,
            details={"tool": "termctl"},
        )  # fmt: skip
    lower_error = dict(lower) if lower is not None else _lower_error(envelope or {})
    hook = _clean((envelope or {}).get("hook"), 128)
    if exit_code == 11:
        code, text = "vetoed", "a hook or a lower tool vetoed the launch"
    elif exit_code == 13 or escalated:
        code = "escalated"
        text = "a hook asked for a review, which is outside this tool"
        if agent_id is not None:
            text += f" (agent-spawn show {agent_id} names the owner)"
    else:
        code = "lower_failed"
        text = (
            f"agent-spawn did not start the session (exit {exit_code})"
            if no_run
            else f"agent-spawn ended with no usable run (exit {exit_code}); the session may exist"
        )
    details: dict[str, Any] = {}
    if code == "lower_failed":
        details["tool"] = "agent-spawn"
    if hook and code != "lower_failed":
        details["hook"] = hook
    if lower_error:
        details["lower_error"] = lower_error
    return LaunchError(code, text, no_run=no_run, agent_id=agent_id, details=details)


def _names_termctl(envelope: Mapping[str, Any] | None) -> bool:
    """True when agent-spawn's error envelope names termctl as the tool it passes a failure of."""
    return envelope is not None and envelope.get("tool") == "termctl"


def _phase_error(run: Run, exit_code: int | None, agent_id: str) -> LaunchError:
    """A run that ended in the launch phase is a failed launch (the pre-run error rule)."""
    lower = {"code": run.outcome, "message": run.end_reason}
    if run.message:
        lower["reason"] = run.message[:MAX_TEXT]
    code = 11 if run.outcome == "vetoed" else exit_code
    return _pre_run_error(code, None, agent_id, escalated=run.outcome == "escalated", lower=lower)


# --- kind check ------------------------------------------------------------------------------


def _signal_failure(signal_name: str) -> LaunchError:
    return LaunchError(
        "lower_failed",
        f"the kind check failed ({signal_name}): agent-spawn does not know the {AGENT_KIND} kind "
        "or would not run it as ticket-create expects",
        no_run=True,
        details={
            "tool": "agent-spawn",
            "lower_error": {"code": "kind_check", "reason": signal_name},
        },
    )


def kind_check(
    launch: Launch, spawn: AgentSpawn, *, timeout: float = KIND_CHECK_TIMEOUT
) -> KindCheck:
    """``launch --dry-run --json`` with the final flags and no result file (Draft order step 5).

    Passes only for exit 0 with ``agent_settings.kind`` equal to ``draft-ticket``,
    ``reads_third_party`` false, ``would_refuse`` null, no warnings, no ``session_plan.warnings``
    and no ``session_plan.profile.fallback`` (a misspelled kind exits 0 with those signals alone).
    ``session_plan.profile.mcp == "inherit"`` is the warning ``mcp_inherited``, not a failure.
    Any other result raises :class:`LaunchError` with ``no_run`` true.
    """
    argv = [spawn.program, *build_argv(launch, dry_run=True)]
    done = spawn.run(argv, env=spawn.env, timeout=timeout, max_output=KIND_CHECK_OUTPUT)
    if done.not_found:
        raise _missing_tool()
    if done.timed_out or done.returncode is None or done.truncated or done.incomplete:
        raise LaunchError(
            "lower_failed",
            "the kind check did not run to the end",
            no_run=True,
            details={"tool": "agent-spawn"},
        )
    doc = _parse_stdout(done.stdout)
    if done.returncode != 0:
        envelope = doc.get("error") if doc is not None else None
        envelope = envelope if isinstance(envelope, dict) else None
        agent = _agent_id(envelope.get("agent_id")) if envelope else None  # pyright: ignore[reportUnknownMemberType]
        raise _pre_run_error(  # pyright: ignore[reportUnknownArgumentType]
            done.returncode, envelope, agent, no_run=True, window=launch.windowed
        )
    if doc is None:
        raise _signal_failure("unreadable_output")
    return _judge_plan(doc)


def kind_check_resume(
    launch: Launch, agent_id: str, spawn: AgentSpawn, *, timeout: float = KIND_CHECK_TIMEOUT
) -> KindCheck:
    """``resume AGENT_ID --dry-run --json`` with the resume flags and no result file: the same
    judgment as :func:`kind_check` (exit 0, ``would_refuse`` null, no warnings) and the document
    must say it is a resume. Any other result raises :class:`LaunchError` with ``no_run`` true."""
    argv = [spawn.program, *build_resume_argv(launch, agent_id, dry_run=True)]
    done = spawn.run(argv, env=spawn.env, timeout=timeout, max_output=KIND_CHECK_OUTPUT)
    if done.not_found:
        raise _missing_tool()
    if done.timed_out or done.returncode is None or done.truncated or done.incomplete:
        raise LaunchError(
            "lower_failed",
            "the resume check did not run to the end",
            no_run=True,
            details={"tool": "agent-spawn"},
        )
    doc = _parse_stdout(done.stdout)
    if done.returncode != 0:
        envelope = doc.get("error") if doc is not None else None
        envelope = envelope if isinstance(envelope, dict) else None
        raise _pre_run_error(  # pyright: ignore[reportUnknownArgumentType]
            done.returncode, envelope, None, no_run=True, window=launch.windowed
        )
    if doc is None or doc.get("resume") is not True:
        raise _signal_failure("unreadable_output")
    return _judge_plan(doc)


def _judge_plan(doc: Mapping[str, Any]) -> KindCheck:
    settings, plan = doc.get("agent_settings"), doc.get("session_plan")
    if (
        not isinstance(settings, dict)
        or not isinstance(plan, dict)
        or doc.get("dry_run") is not True
    ):
        raise _signal_failure("unreadable_output")
    if settings.get("kind") != AGENT_KIND:  # pyright: ignore[reportUnknownMemberType]
        raise _signal_failure("wrong_kind")
    if doc.get("reads_third_party") is not False:
        raise _signal_failure("reads_third_party")
    if doc.get("would_refuse") is not None:
        raise _signal_failure("would_refuse")
    top, inner = doc.get("warnings"), plan.get("warnings")  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(top, list) or top or not isinstance(inner, list) or inner:
        raise _signal_failure("warnings")
    profile = plan.get("profile")  # pyright: ignore[reportUnknownMemberType]
    profile = profile if isinstance(profile, dict) else {}
    if profile.get("fallback") is True:  # pyright: ignore[reportUnknownMemberType]
        raise _signal_failure("fallback")
    if profile.get("mcp") == "inherit":  # pyright: ignore[reportUnknownMemberType]
        return KindCheck(({"code": "mcp_inherited", "message": MCP_INHERITED},))
    return KindCheck()


def _missing_tool() -> LaunchError:
    sibling = siblings.SIBLING_BY_TOOL["agent-spawn"]
    return LaunchError(
        "tool_missing",
        f"agent-spawn was not found or cannot be run. Install with: {sibling.install}",
        no_run=True,
        details={"tool": sibling.tool, "install": sibling.install},
    )


# --- the result file --------------------------------------------------------------------------


def _random_name() -> str:
    return secrets.token_hex(8)


@contextmanager
def result_path(paths: StatePaths, draft_id: str) -> Iterator[Path]:
    """A fresh result-file path under ``results/``: an empty 0600 placeholder created
    ``O_EXCL|O_NOFOLLOW`` with a random name starting with the draft id, removed when the block
    ends. agent-spawn replaces it atomically; a placeholder left empty reads as unusable."""
    if not re.fullmatch(_HEX32, draft_id):
        raise ValueError("the draft id is not 32 lowercase hex characters")
    folder = paths.subdir("results")
    try:
        dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise StateError("internal", 1, f"cannot open results: {exc.strerror}") from None
    name: str | None = None
    try:
        if os.fstat(dfd).st_uid != os.geteuid():
            raise StateError("internal", 1, "results is not owned by the current user")
        try:
            os.fchmod(dfd, 0o700)
        except OSError as exc:
            raise StateError("internal", 1, f"cannot secure results: {exc.strerror}") from None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        for _ in range(8):
            candidate = f"{draft_id}.{_random_name()}.json"
            try:
                os.close(os.open(candidate, flags, 0o600, dir_fd=dfd))
            except FileExistsError:
                continue
            except OSError as exc:
                raise StateError(
                    "internal", 1, f"cannot create a result file: {exc.strerror}"
                ) from None
            name = candidate
            break
        if name is None:
            raise StateError("internal", 1, "cannot find a free result file name")
        yield folder / name
    finally:
        if name is not None:
            try:
                os.unlink(name, dir_fd=dfd)
            except OSError:
                try:  # a directory put in the file's place (unlink cannot remove it)
                    os.rmdir(name, dir_fd=dfd)
                except OSError:
                    pass
        os.close(dfd)


# --- the launch ------------------------------------------------------------------------------


def launch(
    launch: Launch,
    spawn: AgentSpawn,
    paths: StatePaths,
    *,
    tty: Tty | None = None,
    before_spawn: Callable[[], None] | None = None,
    start: Callable[..., Any] = gateway.start_interactive,
    grace: float = FORWARD_GRACE,
    resume_agent: str | None = None,
    after_run: int | None = None,
) -> Launched:
    """Run ``agent-spawn launch`` and map the result (Draft order steps 6 and 7).

    With ``resume_agent`` it runs ``agent-spawn resume AGENT_ID`` instead (the Continue order);
    the result is mapped the same way, and ``resume_agent`` is the agent when the result does not
    name one; ``after_run`` is the agent's last run number before the call (see
    :func:`show_last_run`).

    An interactive launch needs ``tty`` (exit 2 ``no_terminal`` without one): agent-spawn runs on
    the human's terminal, the terminal is snapshotted first and restored in a ``finally``, SIGINT
    is ignored while it runs and SIGTERM and SIGHUP are forwarded to it. A headless launch runs
    with ``--wait`` through the gateway under a bound (the configured ``timeout`` plus a grace
    period), with the same signal handling. The exit code of agent-spawn is read as the run's
    outcome code; see :class:`LaunchError` for what the caller does with a failure.

    ``before_spawn`` runs immediately before agent-spawn is started, after the terminal snapshot
    and the result file; whatever it raises ends the launch with nothing spawned. (The caller
    uses it to honor a signal it remembered while this function prepared.)
    """
    interactive = launch.mode == "interactive" and not launch.windowed  # owns the caller's terminal
    if interactive and tty is None:
        raise usage_error("no_terminal", "an interactive draft needs a terminal")
    with result_path(paths, launch.draft_id) as rpath:
        built = (
            build_argv(launch, result_file=rpath)
            if resume_agent is None
            else build_resume_argv(launch, resume_agent, result_file=rpath)
        )
        argv = [spawn.program, *built]
        stdout = ""
        forwarded: int | None = None
        if interactive:
            assert tty is not None
            bound = None if launch.timeout_s is None else launch.timeout_s + WAIT_GRACE
            with terminal_session(tty):
                if before_spawn is not None:
                    before_spawn()
                code, forwarded = _run_interactive(
                    argv, spawn, launch, tty, bound, start=start, grace=grace
                )
            timed_out = code is None
        else:
            # A headless run, or a window run: stdin closed, no terminal of the caller touched.
            # A window is not bounded without a timeout (a human works in it); SIGINT is forwarded
            # so that Ctrl-C at the caller stops the wait (the session keeps running), where a
            # headless run ignores it.
            if launch.windowed:
                bound = None if launch.timeout_s is None else launch.timeout_s + WAIT_GRACE
                forward = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
                ignore: tuple[int, ...] = ()
            else:
                bound = (launch.timeout_s or HEADLESS_DEFAULT_BOUND) + WAIT_GRACE
                forward = (signal.SIGTERM, signal.SIGHUP)
                ignore = (signal.SIGINT,)
            if before_spawn is not None:
                before_spawn()
            done = spawn.run(
                argv,
                env=spawn.env,
                timeout=bound,
                cwd=None,
                max_output=KIND_CHECK_OUTPUT,
                forward_signals=forward,
                ignore_signals=ignore,
            )
            if done.not_found:
                raise _missing_tool()
            code, stdout, timed_out = done.returncode, done.stdout, done.timed_out
            forwarded = done.forwarded_signal
        doc = _read_result_file(rpath)
    return _map(
        launch, spawn, code, doc, stdout, timed_out, forwarded, resume_agent, after_run,
        window=launch.windowed,
    )  # fmt: skip


def _run_interactive(
    argv: list[str],
    spawn: AgentSpawn,
    launch: Launch,
    tty: Tty,
    bound: float | None,
    *,
    start: Callable[..., Any],
    grace: float,
) -> tuple[int | None, int | None]:
    """Run on the human's terminal; returns ``(exit code or None, forwarded signal)``.

    The code is ``None`` when the bound ran out (the group was ended) and negative when a signal
    ended agent-spawn.
    """
    pending: list[int] = []
    in_main = threading.current_thread() is threading.main_thread()

    def note(signum: int, _frame: FrameType | None) -> None:
        pending.append(signum)

    def drop(_signum: int, _frame: FrameType | None) -> None:
        pass  # a Python handler, not SIG_IGN: it does not survive the exec

    previous: dict[int, Any] = {}
    if in_main:
        previous = {
            signal.SIGINT: signal.signal(signal.SIGINT, drop),
            signal.SIGTERM: signal.signal(signal.SIGTERM, note),
            signal.SIGHUP: signal.signal(signal.SIGHUP, note),
        }
    try:
        try:
            cwd = launch.caller_cwd if launch.cwd == "caller" else None
            proc = start(argv, env=spawn.env, tty_fd=tty.fd, cwd=cwd)
        except gateway.InteractiveStartError as exc:
            if "not found" in str(exc):
                raise _missing_tool() from None
            raise LaunchError(
                "lower_failed",
                "agent-spawn could not be started",
                no_run=True,
                details={"tool": "agent-spawn"},
            ) from None
        deadline = None if bound is None else time.monotonic() + bound
        forwarded: int | None = None
        try:
            ended_by_bound = False
            while True:
                exited = proc.wait(_POLL)
                while pending:
                    sig = pending.pop(0)
                    forwarded = forwarded if forwarded is not None else sig
                    proc.send_signal(sig)
                if exited:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    ended_by_bound = True
                    proc.send_signal(signal.SIGTERM)
                    end = time.monotonic() + grace
                    while not proc.wait(_POLL) and time.monotonic() < end:
                        pass
                    break
        finally:
            proc.close()
        return (None if ended_by_bound else proc.returncode), forwarded
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


def _map(
    spec: Launch,
    spawn: AgentSpawn,
    code: int | None,
    doc: Mapping[str, Any] | None,
    stdout: str,
    timed_out: bool,
    forwarded: int | None,
    agent_hint: str | None = None,
    after_run: int | None = None,
    *,
    window: bool = False,
) -> Launched:
    """Turn the exit code and the result document into a :class:`Launched` or a failure."""
    envelope: Mapping[str, Any] | None = None
    known_agent: str | None = agent_hint
    if doc is not None:
        inner = doc.get("error")
        if isinstance(inner, dict):
            envelope = inner  # pyright: ignore[reportUnknownVariableType]
            known_agent = _agent_id(envelope.get("agent_id"))
        else:
            agent = doc.get("agent")
            known_agent = _agent_id(agent.get("agent_id")) if isinstance(agent, dict) else None  # pyright: ignore[reportUnknownMemberType]
    if timed_out or code is None or code < 0:
        why = (
            "did not finish within its bound"
            if timed_out or code is None
            else (f"was ended by signal {-code}")
        )
        raise LaunchError(
            "lower_failed",
            f"agent-spawn {why}; the session may still exist",
            no_run=False,
            agent_id=known_agent,
            details={"tool": "agent-spawn"},
        )
    if code not in _OUTCOME_EXITS and not _has_run(doc):
        if envelope is None:  # the file gave none (missing, unusable or no error in it)
            parsed = _parse_stdout(stdout) if stdout else None
            inner = parsed.get("error") if parsed is not None else None
            envelope = inner if isinstance(inner, dict) else None  # pyright: ignore[reportUnknownVariableType]
            if envelope:
                known_agent = _agent_id(envelope.get("agent_id")) or known_agent  # pyright: ignore[reportUnknownMemberType]
        if envelope is None and code in _SIGNAL_EXITS:
            raise LaunchError(
                "lower_failed",
                f"agent-spawn ended on a signal (exit {code}) and said nothing; "
                "the session may exist",
                no_run=False,
                details={"tool": "agent-spawn"},
            )
        raise _pre_run_error(code, envelope, known_agent, window=window)
    if doc is not None and envelope is None and doc.get("dry_run") is None:
        run = _run(doc.get("run"), doc.get("first_working_at"))
        if run is not None and known_agent is not None:
            if run.phase == "launch":
                raise _phase_error(run, code, known_agent)
            return Launched(known_agent, run, code, "result_file", forwarded)
    if envelope is not None and code in _OUTCOME_EXITS:
        raise _pre_run_error(code, envelope, known_agent, window=window)
    return _from_show(spec, spawn, code, known_agent, forwarded, after_run)


def _has_run(doc: Mapping[str, Any] | None) -> bool:
    """True for a result object that carries a run (exit 11 or 12 with a launch-phase run)."""
    return (
        doc is not None
        and "error" not in doc
        and doc.get("dry_run") is None
        and isinstance(doc.get("run"), dict)
    )


def _from_show(
    spec: Launch,
    spawn: AgentSpawn,
    code: int | None,
    agent_id: str | None,
    forwarded: int | None,
    after_run: int | None = None,
) -> Launched:
    """The result file was unusable: find the agent and read its last final run."""
    if agent_id is None:
        agent = lookup_agent(spec.draft_id, None, spawn)
        if agent is None:
            raise LaunchError(
                "lower_failed",
                "agent-spawn left no agent for the draft and no usable result",
                no_run=False,
                details={"tool": "agent-spawn"},
            )
        agent_id = agent.agent_id
    run = show_last_run(spawn, agent_id, draft_id=spec.draft_id, after_run=after_run)
    if run.phase == "launch":
        raise _phase_error(run, code, agent_id)
    return Launched(agent_id, run, code, "show", forwarded)


def show_last_run(
    spawn: AgentSpawn,
    agent_id: str,
    *,
    draft_id: str | None = None,
    after_run: int | None = None,
) -> Run:
    """The last final run of ``agent-spawn show AGENT_ID --json``.

    ``after_run`` (a resume) is the number of the run the agent had before the call: a last run
    that is not newer is an earlier run, never the result of this call.

    Raises :class:`gate.AgentLookupError` (exit 12 ``lower_failed``) when the call fails, and
    :class:`LaunchError` (``no_run`` false) when the agent has no run that has ended.
    """
    if not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
        raise AgentLookupError("the agent id is not valid", draft_id=draft_id)
    doc = spawn.call("show", agent_id, "--json", draft_id=draft_id or "")
    assert doc is not None
    runs = doc.get("runs")
    if not isinstance(runs, list) or not runs:
        raise NoEndedRun(
            "lower_failed",
            "agent-spawn show lists no run for the agent",
            no_run=False,
            agent_id=agent_id,
            details={"tool": "agent-spawn"},
        )
    last: object = runs[-1]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(last, dict) and last.get("outcome") is None:  # pyright: ignore[reportUnknownMemberType]
        raise NoEndedRun(
            "lower_failed",
            "the last run of the agent has not ended",
            no_run=False,
            agent_id=agent_id,
            details={"tool": "agent-spawn"},
        )
    outcome = last.get("outcome") if isinstance(last, dict) else None  # pyright: ignore[reportUnknownMemberType]
    run = _run(outcome, last.get("first_working_at") if isinstance(last, dict) else None)  # pyright: ignore[reportUnknownMemberType]
    mode = last.get("mode") if isinstance(last, dict) else None  # pyright: ignore[reportUnknownMemberType]
    number = last.get("run") if isinstance(last, dict) else None  # pyright: ignore[reportUnknownMemberType]
    if run is not None:
        run = replace(
            run,
            mode=mode if mode in ("interactive", "headless") else None,
            number=number if type(number) is int and number > 0 else None,
        )
    if (
        run is not None
        and after_run is not None
        and (run.number is None or run.number <= after_run)
    ):
        raise LaunchError(
            "lower_failed",
            "agent-spawn show lists no run newer than the one before the resume",
            no_run=False,
            agent_id=agent_id,
            details={"tool": "agent-spawn"},
        )
    if run is None:
        raise LaunchError(
            "lower_failed",
            "the last run of the agent has not ended or cannot be read",
            no_run=False,
            agent_id=agent_id,
            details={"tool": "agent-spawn"},
        )
    return run
