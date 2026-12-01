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
from collections.abc import Mapping, Sequence
from typing import Any

from . import prompt, resolve, session, siblings, state, ticketctl_client
from .config import Config
from .errors import CliError
from .gate import AgentSpawn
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


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object whose keys are unique, as the claude-session loader requires."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    """``NaN`` and the infinities are not JSON; the claude-session loader refuses them."""
    raise ValueError(f"non-finite constant {name}")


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
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant
        )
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
    # The replaced profile, else the bundled one (a missing bundled file reads as no denies).
    profile_path = resolve.permission_profile(config)
    if profile_path is None:
        denies, problem = [], "the bundled profile is missing"
    else:
        denies, problem = read_denies(str(profile_path))
    missing = missing_denies(denies)
    if missing:
        why = f" ({problem})" if problem else ""
        warnings.append(
            {
                "code": "profile_missing_deny",
                "message": "permission_profile has no deny rule for: " + ", ".join(missing) + why,
            }
        )

    found = siblings.check_siblings(ctx.env, versions=probe)
    error = siblings.first_error(found)
    any_missing = any(c.status == "missing" for c in found)
    checks.append(_check("siblings", not any_missing, "tool_missing" if any_missing else None))

    # The base config and every ``repos.<id>`` override, merged as the Prepare chain merges them.
    scopes: list[tuple[str | None, Config]] = [(None, config)]
    scopes += [(rid, ctx.config(rid)) for rid in ctx.loaded.repo_ids] if ctx.loaded else []
    notes: list[str] = []
    checks.append(_skill_check(scopes, warnings, notes))
    checks.append(_templates_check(scopes, notes))
    if probe:
        if any_missing:
            checks.append(_skipped("versions"))
        else:
            checks.append(_check("versions", error is None, error.code if error else None))
        checks.insert(4, _skipped("ticketctl") if any_missing else _ticketctl_check(ctx, config))
        checks.append(_skipped("kind_check") if any_missing else _kind_check(ctx, config, warnings))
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
        valid=error is None and all(c["ok"] for c in checks),
        probe=probe,
        checks=checks,
        denies=[sanitize(d)[:MAX_DENY] for d in denies[:MAX_DENIES]],
        warnings=warnings,
    )
    if error is not None:
        raise CliError(error.code, error.message, details=error.details, result=result)
    return Outcome(result, _text(result, notes))


def _ticketctl_check(ctx: Context, config: Any) -> dict[str, Any]:
    """``ticketctl validate --probe --json``: problems it finds are data (``ok: false``)."""
    try:
        client = ticketctl_client.Client(
            ticketctl_client.build_env(ctx.env, config.credential_env),
            config=config.ticketctl_config,
        )
        report = client.validate_probe(site=config.ticketctl_site)
    except CliError as err:
        lower = err.details.get("lower_error")
        code = lower.get("code") if isinstance(lower, Mapping) else None
        return _check("ticketctl", False, code if isinstance(code, str) else err.code)
    return _check("ticketctl", report.ok, None if report.ok else "probe_problems")


PROBE_DRAFT_ID = "0" * 32


def _kind_check(ctx: Context, config: Config, warnings: list[dict[str, str]]) -> dict[str, Any]:
    """``agent-spawn launch --dry-run`` with a probe prompt (no model call, no session).

    A headless plan is checked whatever the configured mode, so no terminal is needed. A failure
    is data (``ok: false``, the lower code); ``mcp_inherited`` is a warning.
    """
    try:
        paths = state.ensure_state_dir(ctx.env)
        text = prompt.build_prompt(
            prompt.Header(draft_id=PROBE_DRAFT_ID, run_token=PROBE_DRAFT_ID),
            idea=None,
            prefetch=None,
        )
        with prompt.write_prompt(paths, PROBE_DRAFT_ID, text) as prompt_file:
            spec = session.Launch.from_config(
                config, draft_id=PROBE_DRAFT_ID, mode="headless", prompt_file=prompt_file
            )
            env = session.session_env(
                ctx.env, extra_names=config.env_allowlist, credential_env=config.credential_env
            )
            result = session.kind_check(spec, AgentSpawn(env=env))
    except CliError as err:
        return _check("kind_check", False, err.code)
    except state.StateError:
        return _check("kind_check", False, "internal")
    for warning in result.warnings:
        if dict(warning) not in warnings:
            warnings.append(dict(warning))
    return _check("kind_check", True, None)


def _scope(repo_id: str | None, text: str) -> str:
    """``text`` for the base config, ``repos.<id>: text`` for an override (sanitized)."""
    return text if repo_id is None else sanitize(f"repos.{repo_id}: {text}")


def _skill_check(
    scopes: list[tuple[str | None, Config]], warnings: list[dict[str, str]], notes: list[str]
) -> dict[str, Any]:
    """The skill preflight as data, for the base config and each repo override: a missing skill
    fails the check, never the exit code. The text output names the directories searched."""
    code: str | None = None
    for repo_id, config in scopes:
        try:
            got = resolve.preflight_skill(config.skill, resolve.plugin_dirs(config))
        except CliError as err:
            code = code or err.code
            dirs = ", ".join((err.details or {}).get("candidates", [])) or "(no plugin directories)"
            line = _scope(repo_id, f"skill {config.skill}: searched {dirs}")
            if line not in notes:
                notes.append(line)
            continue
        for w in got.warnings:
            warning = {"code": w["code"], "message": w["message"]}
            if warning not in warnings:
                warnings.append(warning)
    return _check("skill", code is None, code)


def _templates_check(scopes: list[tuple[str | None, Config]], notes: list[str]) -> dict[str, Any]:
    """Every configured template (base and repo overrides) exists as a regular file with an
    allowed base name; the text output names each template with a problem."""
    failed = False
    for repo_id, config in scopes:
        for c in resolve.check_all_templates(config):
            if c.problem is None:
                continue
            failed = True
            line = _scope(repo_id, f"templates.{c.name}: {c.problem}")
            if line not in notes:
                notes.append(line)
    return _check("templates", not failed, "template_invalid" if failed else None)


def _text(result: Mapping[str, Any], notes: Sequence[str] = ()) -> str:
    lines = [
        f"{c['name']}: {'ok' if c['ok'] else 'failed'}" + (" (skipped)" if c.get("skipped") else "")
        for c in result["checks"]
    ]
    lines += [f"  {sanitize(n)}" for n in notes]
    lines += [f"warning {w['code']}: {w['message']}" for w in result["warnings"]]
    return "\n".join(lines) + "\n"
