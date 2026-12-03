"""The sibling check: are ticketctl and agent-spawn installed and new enough (Dependencies).

``check_siblings`` runs ``<tool> --version`` through the gateway, with an explicit environment the
caller builds (``child_env`` keeps a short allowlist), and returns one ``SiblingCheck`` per tool.
``first_error`` maps the list to the ``CliError`` a command raises (exit 12 ``tool_missing``,
``tool_too_old`` or ``lower_failed``), or ``None``. ``validate`` and ``draft`` (#20) share both.

The tool names are looked up on the ``PATH`` of the environment given; the config names no
binary. A version that cannot be read is never "too old": it is ``unreadable`` (a failed call or
output that is not a version) or, for ``0.0.0``, ``unverified`` (a tool that hard-codes its
``--version``; a caller treats it as a warning).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from . import gateway
from .errors import CliError

# Names copied from the caller's environment into a version probe's environment.
CHILD_ENV_NAMES = ("PATH", "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "LANG")
VERSION_TIMEOUT = 10.0
# V-8: agent-spawn refuses to run without wtctl, even for a launch with ``--worktree none``.
WTCTL_NOTE = ". agent-spawn also needs wtctl installed, even with --worktree none"
MAX_VERSION_OUTPUT = 4096
MAX_VERSION_TEXT = 64
MAX_NUMBER = 999_999_999


@dataclass(frozen=True)
class Sibling:
    tool: str
    minimum: str
    install: str


# docs/interface.md, Dependencies: a test keeps this table and the interface's equal.
SIBLINGS: tuple[Sibling, ...] = (
    Sibling(
        "ticketctl", "0.30.0", "uv tool install git+https://github.com/agent-workflow-kit/ticketctl"
    ),
    Sibling(
        "agent-spawn",
        "0.34.0",
        "uv tool install git+https://github.com/agent-workflow-kit/agent-spawn",
    ),
)
TOOLS = tuple(s.tool for s in SIBLINGS)
SIBLING_BY_TOOL = {s.tool: s for s in SIBLINGS}

# ``present``: found, version not asked. ``ok``: at or above the minimum.
Status = Literal["present", "ok", "missing", "too_old", "unreadable", "unverified"]

Runner = Callable[..., gateway.GatewayResult]


@dataclass(frozen=True, order=False)
class Version:
    major: int
    minor: int
    patch: int
    prerelease: bool = False

    def _key(self) -> tuple[int, int, int, int]:
        return (self.major, self.minor, self.patch, 0 if self.prerelease else 1)

    def __lt__(self, other: Version) -> bool:
        return self._key() < other._key()


# major.minor.patch (no leading zeros), then a prerelease tail or build metadata.
_VERSION = (
    r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
    r"(?P<tail>(?:[-.]?[A-Za-z][0-9A-Za-z.-]{0,30}|-[0-9A-Za-z.-]{1,30})?)"
    r"(?:\+[0-9A-Za-z.-]{1,30})?"
)


def parse_version(text: str, *, tool: str | None = None) -> Version | None:
    """``X.Y.Z[prerelease][+build]``, alone or after the tool's name; ``None`` for anything else."""
    if len(text) > MAX_VERSION_OUTPUT:
        return None
    words = text.strip().split(" ")
    words = [w for w in words if w]
    if len(words) == 2:
        if tool is not None and words[0] != tool:
            return None
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", words[0]):
            return None
        words = words[1:]
    if len(words) != 1:
        return None
    match = re.fullmatch(_VERSION, words[0])
    if match is None:
        return None
    major, minor, patch = (int(g) for g in match.groups()[:3])
    if max(major, minor, patch) > MAX_NUMBER:
        return None
    tail = match.group("tail")
    return Version(major, minor, patch, bool(tail) and not re.fullmatch(r"\.post[0-9]+", tail))


@dataclass(frozen=True)
class SiblingCheck:
    tool: str
    minimum: str
    install: str
    status: Status
    found: str | None = None
    reason: str | None = None


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    """The environment of a probe: a short allowlist, never the caller's credentials."""
    return {k: env[k] for k in CHILD_ENV_NAMES if k in env}


def check_siblings(
    env: Mapping[str, str],
    *,
    versions: bool = True,
    run: Runner = gateway.run,
    timeout: float = VERSION_TIMEOUT,
) -> list[SiblingCheck]:
    """One ``SiblingCheck`` per sibling, in the order of ``SIBLINGS``.

    ``<tool> --version`` runs for each (through ``run``, the gateway by default) with
    ``child_env(env)``: a tool that does not start is ``missing``. With ``versions=False`` a
    tool that started is ``present`` and its output is not read; otherwise it is compared with
    its minimum.
    """
    probe_env = child_env(env)
    return [_check(s, probe_env, versions, run, timeout) for s in SIBLINGS]


def _check(
    spec: Sibling, env: dict[str, str], versions: bool, run: Runner, timeout: float
) -> SiblingCheck:
    def result(status: Status, found: str | None = None, reason: str | None = None):
        return SiblingCheck(spec.tool, spec.minimum, spec.install, status, found, reason)

    got = run([spec.tool, "--version"], env=env, timeout=timeout, max_output=MAX_VERSION_OUTPUT)
    if got.not_found or (got.returncode is None and not got.timed_out):
        return result("missing")
    if not versions:
        return result("present")
    if got.timed_out:
        return result("unreadable", reason="timed out")
    if got.returncode != 0:
        return result("unreadable", reason=f"exit {got.returncode}")
    if got.truncated or got.incomplete:
        return result("unreadable", reason="output too long")
    version = parse_version(got.stdout, tool=spec.tool)
    if version is None:
        return result("unreadable", reason="the output is not a version")
    minimum = parse_version(spec.minimum)
    assert minimum is not None  # the table is checked by a test
    text = _version_text(got.stdout)
    if (version.major, version.minor, version.patch) == (0, 0, 0):
        return result("unverified", found="0.0.0")
    if version < minimum:
        return result("too_old", found=text)
    return result("ok", found=text)


def _version_text(stdout: str) -> str:
    """The version word of an output ``parse_version`` accepted (ASCII, at most 64 characters)."""
    return stdout.split()[-1][:MAX_VERSION_TEXT]


def first_error(checks: Sequence[SiblingCheck]) -> CliError | None:
    """The exit-12 error for the checks: a missing tool first, then an old or unreadable one."""
    missing = [c for c in checks if c.status == "missing"]
    if missing:
        first = missing[0]
        names = ", ".join(c.tool for c in missing)
        installs = "; ".join(f"{c.tool}: {c.install}" for c in missing)
        note = WTCTL_NOTE if any(c.tool == "agent-spawn" for c in missing) else ""
        return CliError(
            "tool_missing",
            f"not found or not executable on PATH: {names}. Install with: {installs}{note}",
            details={"tool": first.tool, "install": first.install},
        )
    for c in checks:
        if c.status == "too_old":
            return CliError(
                "tool_too_old",
                f"{c.tool} {c.found} is older than the minimum {c.minimum}. "
                f"Upgrade with: {c.install}",
                details={
                    "tool": c.tool,
                    "minimum": c.minimum,
                    "found": c.found or "",
                    "install": c.install,
                },
            )
    for c in checks:
        if c.status == "unreadable":
            return CliError(
                "lower_failed",
                f"cannot read the version of {c.tool} ({c.reason}); minimum {c.minimum}",
                details={"tool": c.tool},
            )
    return None


# The link step needs ticketctl 0.37.0, the first release with `link add` (interface:
# Dependencies). The table minimum stays 0.30.0 for every draft that holds no link.
LINK_MINIMUM = "0.37.0"


def link_minimum_error(env: Mapping[str, str], *, run: Runner = gateway.run) -> CliError | None:
    """The exit-12 error when ticketctl is missing or older than ``LINK_MINIMUM``, else ``None``.

    Called only for a draft that holds links (before the screen, also with ``--dry-run``), so a
    draft with no link never makes the call. A version that cannot be read is refused (the link
    step is a write to a second ticket and runs only on a tool known to offer it); ``0.0.0``,
    which a tool that hard-codes its ``--version`` prints, is not compared.
    """
    spec = SIBLING_BY_TOOL["ticketctl"]
    check = _check(
        Sibling(spec.tool, LINK_MINIMUM, spec.install),
        child_env(env),
        True,
        run,
        VERSION_TIMEOUT,
    )
    if check.status in ("ok", "unverified"):
        return None
    return first_error([check])
