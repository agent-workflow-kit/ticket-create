"""``draft``: the Draft order from Prepare to Finish (interface: draft, Draft order).

Public API:

    run(ctx, args)          the command handler (``commands.py``) -> ``runtime.Outcome``
    new_hex(), stdio_is_terminal(), open_tty(), stdin_fd()
                            the four seams of the outside world; tests replace them

The order, for a new draft (``--continue`` is ``draft_continue.py``):

1. Prepare: siblings, then the project, site, type and repo chain, the template check and the
   skill preflight, then the seed (``missing_seed``) and, for an interactive draft, the terminal
   (``no_terminal``). Nothing is written. ``--dry-run`` stops after the kind check.
2. Record: take the lease, write the ``drafting`` row (T1). From here until a session exists, any
   error deletes the row (T2); ``pre-draft`` runs here (a veto or an escalation ends the call).
3. Prefetch, the prompt file (and the staged template), the kind check.
4. Launch, then ``outcomes.settle``: the row becomes ``ready``, ``failed`` or ``abandoned``, or it
   stays ``drafting`` (an orphan) when the run could not be read. The prompt file goes with the
   ``with`` block that wrote it.
5. Finish: the audit record, the post-draft duplicate check, ``post-draft``, the
   review offer (a follow-up that ``cli.main`` runs once the result is printed) and the result.

Signals. The handlers of ``terminal.raise_on_signals`` are installed first, so before the launch a
signal ends the call and deletes the new row. From the launch until the outcome is stored the
signals are only remembered (the launch ignores SIGINT and forwards SIGTERM and SIGHUP to
agent-spawn itself); the call then exits 130, 129 or 143 AFTER the store.

Nothing the seed, the artifact or the session says reaches an argument vector or the
environment: the prompt and the artifact travel as files, and every launch value comes from the
validated config, the grammars and the resolved sources.
"""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import termios
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import (
    audit,
    drafts,
    errors,
    hooks,
    lease,
    log,
    outcomes,
    prefetch,
    prompt,
    resolve,
    session,
    siblings,
    state,
    terminal,
    ticketctl_client,
    transitions,
)
from .config import Config
from .errors import CliError, usage_error
from .gate import AGENT_KIND, AgentLookupError, AgentSpawn
from .records import RecordInvalid
from .runtime import Context, Outcome
from .session import Launched, LaunchError
from .state import StateError
from .terminal import SignalExit, Tty, raise_on_signals
from .terminal import open_tty as _open_tty

__all__ = ["new_hex", "open_tty", "run", "stdin_fd", "stdio_is_terminal"]

_SIGNAL_CODES = {signal.SIGINT: 130, signal.SIGHUP: 129, signal.SIGTERM: 143}
_ORPHAN_HINT = "the draft stays drafting; continue it with draft --continue or discard it"
_VERSION_UNREADABLE = "the version of {tools} reads 0.0.0, so it was not compared with the minimum"


# --- the seams of the outside world ----------------------------------------------------------


def new_hex() -> str:
    """32 lowercase hex characters from the system's random source (a draft id, a run token)."""
    return secrets.token_hex(16)


def stdio_is_terminal() -> bool:
    """True when stdin and stdout are terminals (agent-spawn's ``--placement here`` rule)."""
    return os.isatty(0) and os.isatty(1)


def open_tty() -> Tty:
    """The terminal for an interactive draft; one that cannot be opened is ``no_terminal``."""
    try:
        return _open_tty()
    except CliError as err:
        if err.code != "needs_human":
            raise
        raise usage_error(
            "no_terminal", "an interactive draft needs a terminal that can be opened"
        ) from None


def stdin_fd() -> int:
    return 0


# --- the review offer ------------------------------------------------------------------------


REVIEW_QUESTION = "Review and create now? [y/N] "


def offer_review(**facts: Any) -> Callable[[], Outcome | None] | None:
    """Called after a ``ready`` run, with the lease already released.

    Returns the follow-up that ``cli.main`` runs once the draft's own result is printed, or
    ``None`` when no offer is made. ``facts`` carries ``draft_id``, ``mode``, ``json``,
    ``result_file``, ``no_review`` and ``ctx``. The offer is made only for an interactive run, with
    neither ``--json``, ``--result-file`` nor ``--no-review``, by a human actor (``create`` is
    human-only) on a terminal. A headless run never asks, whatever the terminal.
    """
    ctx: Context = facts["ctx"]
    if (
        facts["mode"] != "interactive"
        or facts["json"]
        or facts["result_file"] is not None
        or facts["no_review"]
        or ctx.actor.startswith("auto:")
        or not ctx.human_present()
    ):
        return None
    draft_id: str = facts["draft_id"]
    return lambda: _review_now(ctx, draft_id)


def _ask_review() -> bool:
    """The question on ``/dev/tty`` through the shared prompt; any trouble with the terminal is
    a decline (the offer never changes what the draft already did)."""
    try:
        with raise_on_signals(), open_tty() as tty:
            return terminal.prompt(tty, REVIEW_QUESTION)
    except (CliError, OSError, termios.error):
        return False


def _review_now(ctx: Context, draft_id: str) -> Outcome | None:
    """Ask; on yes run ``create`` for the draft as a new call and return its result or raise its
    error (its code is the process's). A signal at the question exits 130, 129 or 143."""
    if not _ask_review():
        return None
    from . import commands, create  # late: commands imports this module

    args = commands.create_arguments(draft_id)
    commands.check_create(ctx, args)
    return create.run(ctx, args)


# --- what Prepare decided --------------------------------------------------------------------


@dataclass(frozen=True)
class Prepared:
    """The validated, resolved inputs of one run (no row, no lease, no file yet)."""

    config: Config
    mode: str
    actor: str
    site: str
    project: str
    type: str | None
    repo: str | None
    parent: str | None
    ticket_labels: tuple[str, ...] | None
    seed: str | None
    template: resolve.TemplateCheck | None
    warnings: tuple[dict[str, str], ...]
    make_client: prefetch.MakeClient
    placement: str = "here"  # of an interactive run; a headless run is always "here" and None
    term_placement: str | None = None

    @property
    def headless(self) -> bool:
        return self.mode == "headless"

    @property
    def needs_tty(self) -> bool:
        """Only an interactive run placed ``here`` owns the caller's terminal."""
        return self.mode == "interactive" and self.placement == "here"


def _placement_of(config: Config) -> tuple[str, str | None]:
    """The placement of a new draft's run: the flag, else the config key, else ``here``. A headless
    run has none (its configured value is simply not used); a term placement is for a window."""
    if config.mode == "headless":
        return "here", None
    return config.placement, config.term_placement if config.placement == "window" else None


def default_actor_of(ctx: Context, config: Config, mode: str, placement: str) -> str:
    """``session.default_actor``, where a window run asks the terminal whether a human is there."""
    return session.default_actor(
        config, mode, human_present=placement == "here" or ctx.human_present()
    )


def _prepare(ctx: Context, args: argparse.Namespace) -> Prepared:
    config = ctx.config()
    checks = siblings.check_siblings(ctx.env, versions=True)
    failure = siblings.first_error(checks)
    if failure is not None:
        raise failure
    warnings: list[dict[str, str]] = []
    unverified = [c.tool for c in checks if c.status == "unverified"]
    if unverified:
        warnings.append(
            {
                "code": "version_unreadable",
                "message": _VERSION_UNREADABLE.format(tools=", ".join(unverified)),
            }
        )

    ticket_env = ticketctl_client.build_env(ctx.env, config.credential_env)
    choice = resolve.resolve_project(config, project=args.project, site=args.site)
    site = resolve.resolve_site(config, ticket_env, choice)
    fixed_type = resolve.resolve_type(config, type=args.type, site=site, project=choice.project)
    repo = resolve.resolve_repo(
        config, ctx.env, cwd=Path.cwd(), repo=args.repo, site=site, project=choice.project
    )
    config = ctx.config(repo)  # repos.<id> overrides apply from here on
    template = resolve.check_template(config, fixed_type)
    skill = resolve.preflight_skill(config.skill, resolve.plugin_dirs(config))
    warnings.extend({"code": w["code"], "message": w["message"]} for w in skill.warnings)

    mode = config.mode
    if args.idea_file == "-" and mode != "headless":
        raise usage_error("stdin_conflict", "--idea-file - needs --mode headless")
    seed = prompt.read_seed(idea=args.idea, idea_file=args.idea_file, stdin_fd=stdin_fd())
    if mode == "headless" and seed is None:
        raise usage_error(
            "missing_seed", "a headless draft needs a seed: pass --idea or --idea-file"
        )
    placement, term_placement = _placement_of(config)
    if (
        mode == "interactive"
        and placement == "here"
        and not args.dry_run
        and not stdio_is_terminal()
    ):
        raise usage_error(
            "no_terminal", "an interactive draft needs a terminal on stdin and stdout"
        )
    labels = tuple(x for x in (args.ticket_label or ()) if x) or None  # '' counts as not given
    return Prepared(
        config=config,
        mode=mode,
        actor=ctx.actor_arg or default_actor_of(ctx, config, mode, placement),
        placement=placement,
        term_placement=term_placement,
        site=site,
        project=choice.project,
        type=fixed_type,
        repo=repo,
        parent=args.parent,
        ticket_labels=labels,
        seed=seed,
        template=template,
        warnings=tuple(warnings),
        make_client=prefetch.client_factory(ticket_env, config=config.ticketctl_config),
    )


# --- prefetch, prompt file and kind check ----------------------------------------------------


@dataclass(frozen=True)
class Continuation:
    """What a continuation adds to the prompt: ``refused`` is ``code/detail`` of a refused
    artifact's stored failure, ``previous`` the stored draft's JSON text (a new session only)."""

    refused: str | None = None
    previous: str | None = None


@dataclass(frozen=True)
class Staged:
    prefetch: prefetch.Prefetch
    prompt: prompt.PromptFile
    prompt_path: Path
    input_file: Path | None


def _stage(
    work: ExitStack, prep: Prepared, paths: state.StatePaths, draft_id: str, run_token: str,
    continuation: Continuation | None = None,
) -> Staged:  # fmt: skip
    """Prefetch, the staged template and the prompt file; ``work`` deletes both files."""
    config = prep.config
    tmp = paths.subdir("tmp")
    found = prefetch.run(
        prep.make_client,
        site=prep.site,
        project=prep.project,
        actor=prep.actor,
        type=prep.type,
        seed=prep.seed,
        parent=prep.parent,
        duplicates_enabled=config.duplicates_enabled,
        duplicates_limit=config.duplicates_limit,
        sprints_enabled=config.prefetch_sprints,
        epics_enabled=config.prefetch_epics,
        epic_type=config.epic_type,
        tmp_dir=tmp,
    )
    input_file: Path | None = None
    if prep.template is not None:
        input_file = work.enter_context(prompt.staged_template(tmp, prep.template))
    header = prompt.Header(
        draft_id=draft_id,
        run_token=run_token,
        site=prep.site,
        project=prep.project,
        type=prep.type,
        parent=prep.parent,
        repo=prep.repo,
        ticket_labels=prep.ticket_labels,
        template=prep.template is not None,
        continuation=continuation is not None,
        refused=continuation.refused if continuation is not None else None,
    )
    built = prompt.build_prompt(
        header,
        idea=prep.seed,
        prefetch=found,
        previous=continuation.previous if continuation is not None else None,
    )
    path = work.enter_context(prompt.write_prompt(paths, draft_id, built))
    return Staged(found, built, path, input_file)


def _spec(ctx: Context, prep: Prepared, draft_id: str, staged: Staged) -> session.Launch:
    return session.Launch.from_config(
        prep.config,
        draft_id=draft_id,
        mode=prep.mode,
        prompt_file=staged.prompt_path,
        input_file=staged.input_file,
        repo=prep.repo,
        actor=prep.actor,
        decision_ids=ctx.decision_ids,
        caller_cwd=Path.cwd(),
        placement=prep.placement,
        term_placement=prep.term_placement,
    )


def _agent_spawn(ctx: Context, config: Config) -> AgentSpawn:
    return AgentSpawn(
        env=session.session_env(
            ctx.env, extra_names=config.env_allowlist, credential_env=config.credential_env
        )
    )


def _paths(ctx: Context) -> state.StatePaths:
    return state.ensure_state_dir(ctx.env)


# --- documents -------------------------------------------------------------------------------


def _summary(row: drafts.Draft) -> dict[str, Any]:
    return {
        "draft_id": row.draft_id,
        "status": row.status,
        "origin": row.origin,
        "site": row.site,
        "project": row.project,
        "type": row.type,
        "created_key": row.created_key,
        "created_url": row.created_url,
        "attempts": [
            {
                "n": a.n,
                "generation": a.generation,
                "key": a.key,
                "site": a.site,
                "project": a.project,
                "plan_sha256": a.plan_sha256,
                "body_sha256": a.body_sha256,
                "started_at": a.started_at,
                "outcome": a.outcome,
                "attempt_id": a.attempt_id,
                "ticketctl_attempt_id": a.ticketctl_attempt_id,
                "ticket_key": a.ticket_key,
            }
            for a in row.attempts
        ],
    }


def _session_doc(result: Launched | LaunchError | None) -> dict[str, Any] | None:
    if isinstance(result, Launched):
        run = result.run
        return {
            "agent_id": result.agent_id,
            "phase": run.phase,
            "outcome": run.outcome,
            "end_reason": run.end_reason,
            "first_working_at": run.first_working_at,
        }
    if isinstance(result, LaunchError) and result.agent_id is not None:
        return {
            "agent_id": result.agent_id,
            "phase": None,
            "outcome": None,
            "end_reason": None,
            "first_working_at": None,
        }
    return None


def _document(
    draft: Mapping[str, Any],
    session_doc: Mapping[str, Any] | None,
    warnings: list[dict[str, str]],
    *,
    dry_run: bool = False,
    plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "draft": dict(draft),
        "session": None if session_doc is None else dict(session_doc),
        "dry_run": dry_run,
        "plan": None if plan is None else dict(plan),
        "warnings": warnings,
    }


def _merge(*groups: Any) -> list[dict[str, str]]:
    """The warnings of every group, each ``(code, message)`` once, in order."""
    seen: set[tuple[str, str | None]] = set()
    out: list[dict[str, str]] = []
    for group in groups:
        for w in group:
            key = (w["code"], w.get("message"))
            if key not in seen:
                seen.add(key)
                out.append({k: v for k, v in w.items()})
    return out


def _flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


# --- dry run ---------------------------------------------------------------------------------


def _dry_run(ctx: Context, prep: Prepared) -> Outcome:
    """No row, no lease, no hook, no terminal: the plan, with an in-memory draft id."""
    config = prep.config
    paths = _paths(ctx)
    draft_id, run_token = new_hex(), new_hex()
    spawn = _agent_spawn(ctx, config)
    with ExitStack() as work:
        staged = _stage(work, prep, paths, draft_id, run_token)
        spec = _spec(ctx, prep, draft_id, staged)
        # A planned interactive launch would need a terminal; the kind check never starts a session.
        checked = spec if prep.headless else replace(spec, mode="headless")
        argv = session.build_argv(spec, dry_run=True)
        kind_error: LaunchError | None = None
        kind_warnings: tuple[Mapping[str, str], ...] = ()
        try:
            kind_warnings = session.kind_check(checked, spawn).warnings
        except LaunchError as err:
            kind_error = err
        size = staged.prompt.size
    plan = {
        "site": prep.site,
        "project": prep.project,
        "repo": prep.repo,
        "type": prep.type,
        "skill": config.skill,
        "mode": prep.mode,
        "kind_check": {
            "ok": kind_error is None,
            "kind": AGENT_KIND,
            "reads_third_party": False if kind_error is None else None,
            "warnings": len(kind_warnings),
        },
        "prefetch": staged.prefetch.counts(),
        "prompt_bytes": size,
        "session": {
            "placement": None if prep.headless else prep.placement,
            "term_placement": prep.term_placement,
            "worktree": "none",
            "sandbox": config.sandbox,
            "model": _flag(argv, "--model"),
            "timeout": _flag(argv, "--timeout"),
            "setting_sources": list(config.setting_sources),
        },
    }
    draft = {
        "draft_id": draft_id,
        "status": "drafting",
        "origin": prep.mode,
        "site": prep.site,
        "project": prep.project,
        "type": prep.type,
        "created_key": None,
        "created_url": None,
        "attempts": [],
    }
    warnings = _merge(prep.warnings, staged.prefetch.warnings, kind_warnings)
    doc = _document(draft, None, warnings, dry_run=True, plan=plan)
    if kind_error is not None:
        raise CliError(
            kind_error.code,
            kind_error.message,
            reason=kind_error.reason,
            details=kind_error.details,
            result=doc,
        )
    text = (
        f"dry run: would draft in {prep.site}/{prep.project} ({prep.mode}), "
        f"prompt {size} bytes, nothing launched\n"
    )
    return Outcome(doc, text)


# --- signals ---------------------------------------------------------------------------------


class _Pending:
    """The signals that arrived while they could not end the call."""

    def __init__(self) -> None:
        self.signals: list[int] = []

    def raise_if_any(self) -> None:
        if self.signals:
            first = self.signals[0]
            raise SignalExit(_SIGNAL_CODES.get(signal.Signals(first), 143), first)


@contextmanager
def _deferred() -> Iterator[_Pending]:
    """Remember SIGINT, SIGHUP and SIGTERM instead of raising; the previous handlers come back."""
    pending = _Pending()
    if threading.current_thread() is not threading.main_thread():
        yield pending
        return

    def note(signum: int, _frame: object) -> None:
        pending.signals.append(signum)

    previous = {sig: signal.signal(sig, note) for sig in _SIGNAL_CODES}
    try:
        yield pending
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


# --- the log and the audit -------------------------------------------------------------------


def _log(writer: log.LogWriter, event: str, level: str = "info", **fields: Any) -> None:
    """A log record; a lost one never changes the result (the log is best effort)."""
    try:
        writer.try_append(event, level=level, **fields)
    except RecordInvalid:
        pass


def _log_state(
    writer: log.LogWriter, draft_id: str, before: str | None, after: str, reason: str
) -> None:
    fields: dict[str, Any] = {"draft_id": draft_id, "from": before, "to": after, "reason": reason}
    _log(writer, "draft_state", **fields)


def _audit(
    writer: audit.AuditWriter,
    ctx: Context,
    prep: Prepared,
    draft_id: str,
    agent_id: str | None,
    outcome: str,
    code: str | None,
) -> str:
    """The one ``outcome`` record of a draft run. Returns a notice when it could not be written."""
    inputs: dict[str, Any] = {"draft_id": draft_id, "origin": prep.mode}
    if agent_id is not None:
        inputs["agent_id"] = agent_id
    result: dict[str, Any] = {"outcome": outcome}
    if code is not None:
        result["code"] = code
    try:
        writer.append(
            audit.AuditEntry(
                phase="outcome",
                attempt_id=None,
                actor=prep.actor,
                decision_ids=ctx.decision_ids,
                action="draft",
                target=draft_id,
                inputs=inputs,
                result=result,
            )
        )
    except (audit.AuditWriteError, RecordInvalid):
        return "the audit record could not be written"
    return ""


# --- the real run ----------------------------------------------------------------------------


def _cli_error(exc: StateError) -> CliError:
    code = exc.code if exc.code in errors.EXIT_CODES else "internal"
    reason = exc.reason if isinstance(exc, transitions.TransitionError) else None
    return CliError(code, exc.message, reason=reason)


@dataclass
class _Trace:
    """What the ``command`` log event reports, filled in as the run goes."""

    draft_id: str | None = None
    artifact_sha256: str | None = None


def _discard(conn: Any, draft_id: str, run_token: str, check: Any) -> None:
    """T2: delete the new row after an error before any session existed. A failure here (the
    lease was lost, the row is gone) never hides the error being handled. A signal that arrives
    meanwhile is remembered, so it cannot cut the delete short, and ends the call afterwards."""
    with _deferred() as pending:
        try:
            transitions.apply(conn, draft_id, "T2", check_lease=check, run_token=run_token)
        except (StateError, ValueError):
            pass
    pending.raise_if_any()


def _release(held: lease.Lease, conn: Any) -> None:
    try:
        held.release(conn)
    except StateError:
        pass  # an unreleased lease expires; the result of the run stands


def _run_new(
    ctx: Context, args: argparse.Namespace, prep: Prepared, paths: state.StatePaths,
    logger: log.LogWriter, trace: _Trace,
) -> Outcome:  # fmt: skip
    config = prep.config
    spawn = _agent_spawn(ctx, config)
    auditor = audit.open_audit(paths.root)
    draft_id, run_token = new_hex(), new_hex()
    trace.draft_id = draft_id
    with ExitStack() as stack:
        # First in, last out: an async hook is awaited (or, on an error, cancelled) after the lease
        # is released, and a hook still running never outlives the call.
        runner = stack.enter_context(
            hooks.HookRunner(
                config.hooks, env=ctx.env, credential_env=config.credential_env, logger=logger
            )
        )
        tty = stack.enter_context(open_tty()) if prep.needs_tty else None
        store = stack.enter_context(state.open_store(ctx.env))
        try:
            held = lease.acquire(
                store,
                draft_id,
                opener=lambda: state.open_store(ctx.env),
                on_event=log.lease_callback(logger),
            )
        except lease.LeaseHeld:
            raise CliError(
                "unavailable", "the draft is in use by another process", reason="locked"
            ) from None
        stack.callback(_release, held, store.conn)  # runs after the renewal thread stopped
        stack.enter_context(held.renewing())
        conn, check = store.conn, held.check_token

        seed = drafts.Seed(
            type=prep.type,
            parent=prep.parent,
            ticket_labels=prep.ticket_labels,
            has_seed=prep.seed is not None,
            seed_bytes=len(prep.seed.encode("utf-8")) if prep.seed is not None else 0,
            placement=prep.placement,
            term_placement=prep.term_placement,
        )
        result: Launched | LaunchError | None = None
        staged: Staged | None = None
        spec: session.Launch | None = None
        kind_warnings: tuple[Mapping[str, str], ...] = ()
        with ExitStack() as work:
            # From the row (T1) until the signals are deferred, any error ends the call and
            # deletes the row: one handler covers the whole window, however early it opens.
            try:
                transitions.apply(
                    conn, draft_id, "T1", check_lease=check, origin=prep.mode, site=prep.site,
                    project=prep.project, run_token=run_token, repo=prep.repo, type=prep.type,
                    seed=seed,
                )  # fmt: skip
                _log_state(logger, draft_id, None, "drafting", "draft_started")
                try:
                    runner.pre(
                        "pre-draft", draft_id,
                        {
                            "origin": prep.mode, "site": prep.site, "project": prep.project,
                            "type": prep.type, "mode": prep.mode, "skill": config.skill,
                            "has_seed": seed.has_seed, "seed_bytes": seed.seed_bytes,
                            "continue": False,
                        },
                    )  # fmt: skip
                    staged = _stage(work, prep, paths, draft_id, run_token)
                    spec = _spec(ctx, prep, draft_id, staged)
                    started = time.monotonic()
                    try:
                        kind_warnings = session.kind_check(spec, spawn).warnings
                    finally:
                        _log(logger, "lower_call", tool="agent-spawn", call="kind_check",
                             exit_code=None, draft_id=draft_id,
                             duration_ms=int((time.monotonic() - started) * 1000))  # fmt: skip
                except LaunchError as err:
                    result = err  # no run: settle deletes the row and tears down its record
                pending: _Pending = work.enter_context(_deferred())
            except BaseException:
                _discard(conn, draft_id, run_token, check)
                raise

            # The deferral ends with ``work``, before the prompt file goes and before Finish.
            if result is None:
                assert spec is not None
                result = _launch(
                    spec,
                    spawn,
                    paths,
                    tty,
                    conn,
                    draft_id,
                    run_token,
                    check,
                    logger,
                    before_spawn=pending.raise_if_any,
                )
                if isinstance(result, Launched) and result.forwarded_signal is not None:
                    pending.signals.append(result.forwarded_signal)
            if isinstance(result, Launched):
                run = result.run
                _log(
                    logger, "session", draft_id=draft_id, agent_id=result.agent_id,
                    phase=run.phase, outcome=run.outcome, end_reason=run.end_reason,
                )  # fmt: skip
            settled = outcomes.settle(
                conn, draft_id, result, run_token=run_token, headless=prep.headless,
                cap=config.artifact_bytes, title_chars=config.title_chars,
                check_lease=check, new_draft=True, spawn=spawn, actor=prep.actor,
            )  # fmt: skip
            row = settled.applied.draft if settled.applied is not None else None
            notice = _record(ctx, prep, auditor, logger, trace, draft_id, result, settled, row)
        final = _finish(ctx, args, prep, paths, trace, draft_id, result, settled, row, staged,
                        kind_warnings, notice, runner)  # fmt: skip
        pending.raise_if_any()
    # The lease is released here (the stack is closed, the async hooks are done), as the review
    # offer needs. A returned error is raised only now: leaving the stack by it would cancel them.
    if isinstance(final, CliError):
        raise final
    assert isinstance(final, Outcome)
    if row is not None and row.status == "ready":
        follow_up = offer_review(
            draft_id=draft_id, mode=prep.mode, json=ctx.json, result_file=args.result_file,
            no_review=args.no_review, ctx=ctx,
        )  # fmt: skip
        if follow_up is not None:
            final = replace(final, follow_up=follow_up)
    return final


def _launch(
    spec: session.Launch, spawn: AgentSpawn, paths: state.StatePaths, tty: Tty | None,
    conn: Any, draft_id: str, run_token: str, check: Any, logger: log.LogWriter,
    before_spawn: Callable[[], None] | None = None,
) -> Launched | LaunchError:  # fmt: skip
    """``session.launch``; a failure that means "no session was started" deletes the row.

    A failure to find the agent after the launch means a session may exist: that is an orphan,
    settled and recorded like any unreadable run (the row stays ``drafting``)."""
    started = time.monotonic()
    try:
        return session.launch(spec, spawn, paths, tty=tty, before_spawn=before_spawn)
    except LaunchError as err:
        return err
    except AgentLookupError as err:  # the session ran; its run could not be found: an orphan
        return LaunchError(err.code, err.message, no_run=False, details=err.details)
    except termios.error as err:  # the terminal snapshot failed: nothing was spawned
        _discard(conn, draft_id, run_token, check)
        raise usage_error(
            "no_terminal", f"the terminal cannot be used for the session: {err}"
        ) from None
    except (CliError, StateError, ValueError, SignalExit):  # refused before agent-spawn started
        _discard(conn, draft_id, run_token, check)
        raise
    finally:
        _log(logger, "lower_call", tool="agent-spawn", call="launch", exit_code=None,
             draft_id=draft_id, duration_ms=int((time.monotonic() - started) * 1000))  # fmt: skip


def _record(
    ctx: Context, prep: Prepared, auditor: audit.AuditWriter, logger: log.LogWriter,
    trace: _Trace, draft_id: str, result: Launched | LaunchError,
    settled: outcomes.Settled, row: drafts.Draft | None, prior: str = "drafting",
) -> str:  # fmt: skip
    """The audit record and the ``draft_state`` event of a stored outcome (nothing for a refused
    launch whose row is gone: no draft exists to record). ``prior`` is the status the run began
    from (``ready`` for a continued ready draft)."""
    out = settled.outcome
    if row is not None and row.artifact is not None:
        trace.artifact_sha256 = row.artifact.sha256
    if out.action == "pre_run" and row is None:
        return ""
    agent_id = out.agent_id or (result.agent_id if isinstance(result, LaunchError) else None)
    if out.action == "orphan":
        verdict, code = "unknown", out.error_code
    elif out.error_code is None:
        verdict, code = "ready", None
    elif out.action == "abandon":
        verdict, code = "abandoned", out.error_code
    else:
        verdict, code = "failed", out.error_code
    if row is not None:
        _log_state(logger, draft_id, prior, row.status, out.error_code or "done")
    return _audit(auditor, ctx, prep, draft_id, agent_id, verdict, code)


def _finish(
    ctx: Context, args: argparse.Namespace, prep: Prepared, paths: state.StatePaths,
    trace: _Trace, draft_id: str, result: Launched | LaunchError, settled: outcomes.Settled,
    row: drafts.Draft | None, staged: Staged | None,
    kind_warnings: tuple[Mapping[str, str], ...], notice: str, runner: hooks.HookRunner,
) -> Outcome | CliError:  # fmt: skip
    """Build the result (or the error) and run the steps after the store."""
    config = prep.config
    out = settled.outcome
    extra: list[dict[str, str]] = []
    for code in settled.warnings:
        if code == "teardown_failed" and out.agent_id is not None:
            extra.append(
                {
                    "code": "teardown_failed",
                    "message": f"agent-spawn teardown {out.agent_id} failed; "
                    "run it again, or discard or prune the draft to retry",
                }
            )
    warnings = _merge(
        prep.warnings, staged.prefetch.warnings if staged else (), kind_warnings, extra
    )
    err = out.error()
    if out.action == "orphan":
        assert err is not None
        return CliError(
            err.code, f"{err.message}; {_ORPHAN_HINT}", reason=err.reason, details=err.details,
            draft_id=draft_id,
        )  # fmt: skip
    if err is None and row is not None:
        # a stored artifact: the post-draft duplicate check, then the hook
        found = prefetch.duplicate_warnings(
            prep.make_client,
            site=prep.site,
            project=prep.project,
            title=row.title or "",
            limit=config.duplicates_limit,
            enabled=config.duplicates_enabled and bool(row.title),
            tmp_dir=paths.subdir("tmp"),
        )
        warnings = _merge(warnings, found)
    if row is not None and row.status in ("ready", "failed", "abandoned"):
        runner.post("post-draft", draft_id, _post_draft_fields(row, result))
    if err is None:
        assert row is not None
        doc = _document(_summary(row), _session_doc(result), warnings)
        text = (
            f"Draft {draft_id} is ready.\n"
            f"Next: review it and create the ticket with: ticket-create create {draft_id}\n"
        )
        text += "".join(f"warning {w['code']}: {w.get('message', '')}\n" for w in warnings)
        if notice:
            text += f"warning: {notice}\n"
        return Outcome(doc, text)

    message = err.message
    if out.hint == "never_started":
        message += (
            f"; the session never started working: check that the skill {config.skill} exists"
        )
    if out.action in ("fail", "abandon"):
        message += f"; continue with: ticket-create draft --continue {draft_id}"
    if row is None:  # a refused launch: the new row is gone, there is no draft to name
        return CliError(
            err.code, message, reason=err.reason, details=err.details,
        )  # fmt: skip
    doc = _document(_summary(row), _session_doc(result), warnings)
    return CliError(
        err.code, message, reason=err.reason, details=err.details, draft_id=draft_id, result=doc
    )


def _post_draft_fields(row: drafts.Draft, result: Launched | LaunchError) -> dict[str, Any]:
    """The ``post-draft`` fields of a stored row: enums, counts and a hash, never a text."""
    failure = row.failure
    if failure is not None:
        outcome = failure.outcome
    else:
        outcome = result.run.outcome if isinstance(result, Launched) else None
    stored = row.artifact is not None
    return {
        "origin": row.origin,
        "status": row.status,
        "failure": (
            {"code": failure.code, "outcome": failure.outcome, "detail": failure.detail}
            if failure is not None
            else None
        ),
        "outcome": outcome,
        "site": row.site,
        "project": row.project,
        "type": row.type,
        "sizes": (
            {"title": len(row.title or ""), "body": len(row.body_md or "")} if stored else None
        ),
        "artifact_sha256": row.artifact.sha256 if row.artifact is not None else None,
    }


def _real_run(ctx: Context, args: argparse.Namespace, prep: Prepared) -> Outcome:
    return _logged(
        ctx, lambda paths, logger, trace: _run_new(ctx, args, prep, paths, logger, trace)
    )


def _logged(
    ctx: Context, body: Callable[[state.StatePaths, log.LogWriter, _Trace], Outcome]
) -> Outcome:
    """Run ``body`` with the state directory open, a state error as its exit, and the ``command``
    log event written however the call ends."""
    started = time.monotonic()
    try:
        paths = _paths(ctx)
    except StateError as exc:
        raise _cli_error(exc) from None
    logger = log.open_log(paths.root)
    trace = _Trace()
    code = 1
    try:
        try:
            out = body(paths, logger, trace)
        except StateError as exc:
            raise _cli_error(exc) from None
        code = 0
        return out
    except CliError as err:
        code = err.exit_code
        raise
    except SignalExit as sig:
        code = sig.code
        raise
    finally:
        fields: dict[str, Any] = {
            "command": "draft",
            "exit_code": code,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        if trace.draft_id is not None:
            fields["draft_id"] = trace.draft_id
        if trace.artifact_sha256 is not None:
            fields["artifact_sha256"] = trace.artifact_sha256
        _log(logger, "command", "info" if code == 0 else "warn", **fields)


# --- the handler -----------------------------------------------------------------------------


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    """``draft`` (the Draft order), or ``draft --continue`` (the Continue order)."""
    with raise_on_signals():
        if args.continue_id is not None:
            from . import draft_continue  # a late import: that module builds on this one

            return draft_continue.run(ctx, args)
        prep = _prepare(ctx, args)
        if args.dry_run:
            return _dry_run(ctx, prep)
        return _real_run(ctx, args, prep)
