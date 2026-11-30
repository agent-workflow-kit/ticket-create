"""``validate``: the offline setup check (interface: validate).

It loads nothing the dispatcher has not loaded, runs only the ``--version`` probes of the
siblings (through the gateway) and makes no network call. Every failed check other than a config
that does not load (exit 2) and a sibling problem (exit 12) is data with exit 0; the document
``{valid, probe, checks[], profile_denies[], warnings[]}`` is printed whatever the exit code, with
the failure as its ``error`` member for exit 2 and 12.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from collections.abc import Mapping
from typing import Any

from . import siblings, ticketctl_client
from .errors import CliError
from .runtime import Context, Outcome
from .sanitize import sanitize

PROFILE_CAP = 1024 * 1024
MAX_DENIES = 200  # schemas/cli/validate.json: profile_denies maxItems
MAX_DENY = 256  # and its items' maxLength
# Programs a draft session's profile must deny, in the order the message names them.
REQUIRED_DENIES = ("ticketctl", "agent-spawn", "ticket-create", "mcp__*")
MCP_WILDCARD = "mcp__*"

CREDENTIAL_ENV_EMPTY = (
    "credential_env is empty: hooks and the editor inherit the ticket system's token variable; "
    "list its name in credential_env"
)


def _check(name: str, ok: bool, code: str | None, **extra: bool) -> dict[str, Any]:
    return {"name": name, "ok": ok, "code": code, **extra}


def _skipped(name: str) -> dict[str, Any]:
    """A check that did not run (a later issue wires it): it never fails ``valid``."""
    return _check(name, True, None, skipped=True)


def config_failure(args: argparse.Namespace, err: CliError) -> CliError:
    """The document for a config that does not load (exit 2): the same error, with a result."""
    result = _document(
        valid=False,
        probe=bool(args.probe),
        checks=[_check("config", False, "invalid_config")],
        denies=[],
        warnings=[],
    )
    return CliError(err.code, err.message, reason=err.reason, details=err.details, result=result)


def _document(
    *,
    valid: bool,
    probe: bool,
    checks: list[dict[str, Any]],
    denies: list[str],
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    return {
        "valid": valid,
        "probe": probe,
        "checks": checks,
        "profile_denies": denies,
        "warnings": warnings,
    }


def _read_profile(path: str) -> object | None:
    """The profile's JSON, following symlinks (a dotfile setup), or ``None`` when unusable."""
    # O_NONBLOCK so a FIFO cannot hang the open; only a regular file is read.
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1  # the file object owns it now
            raw = handle.read(PROFILE_CAP + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > PROFILE_CAP:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def read_denies(path: str) -> tuple[list[str], str | None]:
    """The ``permissions.deny`` strings of a profile file, or no denies and why it was unusable."""
    value = _read_profile(path)
    if value is None:
        return [], "the file cannot be read or is not JSON"
    permissions = value.get("permissions") if isinstance(value, Mapping) else None
    deny = permissions.get("deny") if isinstance(permissions, Mapping) else None
    if not isinstance(deny, list):
        return [], "it has no permissions.deny list"
    return [d for d in deny if isinstance(d, str)], None


def _covers(rule: str, program: str) -> bool:
    """A Bash deny rule counts for a program only as the whole program: ``Bash(program)``,
    ``Bash(program:*)``, ``Bash(program *)`` or ``Bash(program*)``; a narrower rule does not."""
    return rule in (
        f"Bash({program})",
        f"Bash({program}:*)",
        f"Bash({program} *)",
        f"Bash({program}*)",
    )


def missing_denies(denies: list[str]) -> list[str]:
    """The entries of ``REQUIRED_DENIES`` that no rule covers."""
    missing: list[str] = []
    for program in REQUIRED_DENIES:
        if program == MCP_WILDCARD:
            covered = MCP_WILDCARD in denies
        else:
            covered = any(_covers(rule, program) for rule in denies)
        if not covered:
            missing.append(program)
    return missing


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    config = ctx.config()
    probe = bool(args.probe)
    warnings: list[dict[str, str]] = []
    checks = [_check("config", True, None)]

    if not config.credential_env:
        warnings.append({"code": "credential_env_empty", "message": CREDENTIAL_ENV_EMPTY})

    denies: list[str] = []
    if config.permission_profile is not None:
        # TODO(#24): list the bundled profile's denies when no profile is replaced.
        denies, problem = read_denies(str(config.permission_profile))
        missing = missing_denies(denies)
        if missing:
            why = f" ({problem})" if problem else ""
            warnings.append(
                {
                    "code": "profile_missing_deny",
                    "message": "permission_profile has no deny rule for: "
                    + ", ".join(missing)
                    + why,
                }
            )

    found = siblings.check_siblings(ctx.env, versions=probe)
    error = siblings.first_error(found)
    any_missing = any(c.status == "missing" for c in found)
    checks.append(_check("siblings", not any_missing, "tool_missing" if any_missing else None))

    # TODO(#20): the skill preflight and template checks ("skill", "templates") join here.
    if probe:
        if any_missing:
            checks.append(_skipped("versions"))
        else:
            checks.append(_check("versions", error is None, error.code if error else None))
        # TODO(#25): the kind check and the ``mcp_inherited`` warning are listed as skipped until
        # that issue wires them.
        checks.insert(2, _skipped("ticketctl") if any_missing else _ticketctl_check(ctx, config))
        checks.append(_skipped("kind_check"))
        if any(c.status == "unverified" for c in found):
            tools = ", ".join(c.tool for c in found if c.status == "unverified")
            warnings.append(
                {
                    "code": "version_unreadable",
                    "message": f"the version of {tools} reads 0.0.0, so it was not compared "
                    "with the minimum",
                }
            )

    result = _document(
        valid=error is None,
        probe=probe,
        checks=checks,
        denies=[sanitize(d)[:MAX_DENY] for d in denies[:MAX_DENIES]],
        warnings=warnings,
    )
    if error is not None:
        raise CliError(error.code, error.message, details=error.details, result=result)
    return Outcome(result, _text(result))


def _ticketctl_check(ctx: Context, config: Any) -> dict[str, Any]:
    """``ticketctl validate --probe --json``: problems it finds are data (``ok: false``)."""
    client = ticketctl_client.Client(
        ticketctl_client.build_env(ctx.env, config.credential_env), config=config.ticketctl_config
    )
    try:
        report = client.validate_probe(site=config.ticketctl_site)
    except CliError as err:
        lower = err.details.get("lower_error")
        code = lower.get("code") if isinstance(lower, Mapping) else None
        return _check("ticketctl", False, code if isinstance(code, str) else err.code)
    return _check("ticketctl", report.ok, None if report.ok else "probe_problems")


def _text(result: Mapping[str, Any]) -> str:
    lines = [
        f"{c['name']}: {'ok' if c['ok'] else 'failed'}" + (" (skipped)" if c.get("skipped") else "")
        for c in result["checks"]
    ]
    lines += [f"warning {w['code']}: {w['message']}" for w in result["warnings"]]
    return "\n".join(lines) + "\n"
