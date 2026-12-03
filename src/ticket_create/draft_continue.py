"""``draft --continue``: the Continue order (interface: Continue order, Gate, Session outcomes).

Public API:

    run(ctx, args)      the handler ``draft.run`` calls for ``--continue`` -> ``runtime.Outcome``

The order:

1. Prepare: the siblings, then the gate (``gate.enter``: the live check, the Gate table and the
   lease) and ``pre-draft`` with ``continue: true``. A veto, an escalation or a refusal writes
   nothing. ``--dry-run`` stops after the gate and takes no lease.
2. Adopt (a ``drafting`` orphan whose parked agent's last run is a finished ``done`` with a
   non-implicit report): the artifact is read first (:func:`outcomes.read_content`) and a run
   token that differs means "not ours", never a stored failure; anything else is settled like a
   live run, with the origin from the run's own record and no new run.
3. Pick the way: resume the parked agent when it started working, else a new session from the
   stored artifact (the parked agent is looked up again and torn down first, before T3; a failed
   teardown refuses the call with exit 12, nothing written), else exit 20
   ``draft_not_resumable``. A resume that fails before a run, with an artifact stored, falls back
   to the new session once.
4. Record (T3: a new run token, the ``headless`` origin) and launch or resume; the outcome is
   stored as for a new draft (T5 or T6) with ``new_draft=False``, so a pre-run error is T4.

What an error leaves behind. Everything before T3 writes nothing. T3 of a ``failed`` or
``abandoned`` draft makes it ``drafting`` for the run; when the run turns out never to have
existed (a pre-run error, a refusal, a signal before the spawn) :func:`_restore` puts the stored
origin and failure back, so the draft is as it was (its run token, and a cleared agent id after a
torn-down agent, are the only changes; the run token is never printed). A ``drafting`` orphan
stays ``drafting``; a stored artifact keeps ``ready``. A run that may exist but could not be read
is an orphan (exit 12, ``drafting`` or ``ready``).

The stored artifact and failure are hostile text: the artifact reaches the prompt only as the
nonce-fenced ``previous`` block of a file, the failure only as its two closed values.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Any, Literal

from . import (
    audit,
    drafts,
    gate,
    grammars,
    hooks,
    log,
    outcomes,
    prefetch,
    resolve,
    session,
    siblings,
    state,
    ticketctl_client,
    transitions,
)
from . import draft as d
from .config import Config
from .errors import CliError, usage_error
from .runtime import Context, Outcome
from .session import Launched, LaunchError, Run
from .state import StateError
from .terminal import SignalExit, Tty

__all__ = ["run"]

_REFUSED_CODES = frozenset({"artifact_missing", "artifact_invalid"})
Way = Literal["resume", "new"]
_NEVER_NEW = 10**9  # a resume whose agent has no run number accepts no run read from ``show``


# --- prepare ---------------------------------------------------------------------------------


def _sibling_warnings(ctx: Context) -> list[dict[str, str]]:
    checks = siblings.check_siblings(ctx.env, versions=True)
    failure = siblings.first_error(checks)
    if failure is not None:
        raise failure
    unverified = [c.tool for c in checks if c.status == "unverified"]
    if not unverified:
        return []
    return [
        {
            "code": "version_unreadable",
            "message": d._VERSION_UNREADABLE.format(tools=", ".join(unverified)),
        }
    ]


def _placement(args: argparse.Namespace, row: drafts.Draft, mode: str) -> tuple[str, str | None]:
    """The placement of a continuation: the stored one (``here`` for a draft that stores none),
    unless ``--placement`` or ``--term-placement`` says otherwise for this run only. The config
    keys are not read, so changing the config never moves an existing draft. A headless run has
    no window: a flag is then an invalid combination and the stored value is not used."""
    if mode == "headless":
        if args.placement is not None or args.term_placement is not None:
            raise usage_error(
                "invalid_combination", "--placement and --term-placement need an interactive run"
            )
        return "here", None
    placement = args.placement or row.seed.placement
    if args.term_placement is not None and placement != "window":
        raise usage_error("invalid_combination", "--term-placement needs the placement window")
    if placement != "window":
        return placement, None
    return placement, args.term_placement or row.seed.term_placement


def _prepare(
    ctx: Context,
    args: argparse.Namespace,
    base: Config,
    row: drafts.Draft,
    warnings: list[dict[str, str]],
) -> d.Prepared:
    """The inputs of the run from the stored row (the stored draft is the seed)."""
    if row.repo is not None and len(row.repo) > grammars.REPO_MAX:
        # a row written before the limit existed: refuse it rather than send it on to a launch
        raise usage_error(
            "invalid_argument",
            f"the stored repo id is over {grammars.REPO_MAX} characters; discard the draft",
        )
    config = ctx.config(row.repo)  # repos.<id> overrides apply from here on
    mode = config.mode
    placement, term_placement = _placement(args, row, mode)
    ticket_env = ticketctl_client.build_env(ctx.env, base.credential_env)
    return d.Prepared(
        config=config,
        mode=mode,
        actor=ctx.actor_arg or d.default_actor_of(ctx, config, mode, placement),
        placement=placement,
        term_placement=term_placement,
        site=row.site,
        project=row.project,
        type=row.seed.type,
        repo=row.repo,
        parent=row.seed.parent,
        ticket_labels=row.seed.ticket_labels,
        seed=None,  # the idea text is never stored
        template=None,  # checked only where a template is staged: a new session (:func:`_try`)
        warnings=tuple(warnings),
        make_client=prefetch.client_factory(ticket_env, config=config.ticketctl_config),
    )


def _previous_text(row: drafts.Draft) -> str:
    """The stored draft as JSON text for the ``previous`` block (the run token is not in it)."""
    doc = {
        "type": row.type,
        "title": row.title,
        "body_md": row.body_md,
        "parent": row.parent,
        "labels": list(row.ticket_labels),
        "assignee": row.assignee,
        "fields": row.fields,
        "links": [
            {"type": link.type, "direction": link.direction, "other": link.other}
            for link in row.links
        ],
        "notes": row.notes,
    }
    return json.dumps(doc, ensure_ascii=True, indent=2, sort_keys=True)


def _continuation(row: drafts.Draft, way: Way) -> d.Continuation:
    refused = None
    failure = row.failure
    if failure is not None and failure.code in _REFUSED_CODES:
        refused = failure.code if failure.detail is None else f"{failure.code}/{failure.detail}"
    return d.Continuation(refused, _previous_text(row) if way == "new" else None)


# --- what the continuation does with the agent -----------------------------------------------


def _last_run(spawn: gate.AgentSpawn, agent: gate.Agent | None, draft_id: str) -> Run | None:
    """The last ended run of a parked agent; ``None`` for no agent or no run that has ended. A
    run record that cannot be read is exit 12 ``lower_failed``, never "the agent never worked"."""
    if agent is None or agent.status != "parked":
        return None
    try:
        return session.show_last_run(spawn, agent.agent_id, draft_id=draft_id)
    except session.NoEndedRun:
        return None  # a run that has not ended is neither adopted nor resumed
    except LaunchError as err:
        raise gate.AgentLookupError(err.message, draft_id=draft_id) from None


def _finished_report(run: Run) -> bool:
    report = run.report
    return run.outcome == "done" and report is not None and not report.implicit


def _choose(row: drafts.Draft, agent: gate.Agent | None, last: Run | None) -> Way:
    parked = agent is not None and agent.status == "parked"
    parked_and_worked = parked and last is not None and bool(last.first_working_at)
    if row.artifact is None or row.failure is not None:
        if parked_and_worked:
            return "resume"
        if row.artifact is not None:
            return "new"
        raise CliError(
            "refused",
            "there is nothing to continue from: no draft is stored and no agent started working",
            reason="draft_not_resumable",
            draft_id=row.draft_id,
        )
    return "new"


def _no_agent_error(err: LaunchError) -> LaunchError:
    """The same refusal without the agent id: a resumed agent is never torn down as "made by
    this launch" (it is the draft's own parked agent)."""
    return LaunchError(
        err.code, err.message, no_run=err.no_run, agent_id=None, reason=err.reason,
        details=dict(err.details),
    )  # fmt: skip


def _restore(
    conn: Any, check: Any, logger: log.LogWriter, before: drafts.Draft, run_token: str
) -> None:  # fmt: skip
    """Undo what T3 changed for a run that never existed: the ``origin`` goes back, and a
    ``failed`` or ``abandoned`` draft without an artifact goes back to its stored status and
    failure (the reverse ``draft_state`` event is logged). A failure here never hides the error
    being handled. For a new session the old parked agent was torn down before T3 and stays gone:
    the artifact is kept, its resumability is lost (a cleared agent id)."""
    try:
        back = transitions.undo_continue(
            conn, before.draft_id, check_lease=check, before=before, run_token=run_token
        )
    except (CliError, StateError, ValueError):
        return
    if back:
        d._log_state(logger, before.draft_id, "drafting", before.status, "draft_continue_restored")


class _Defer:
    """The remembered-signals scope of the run, entered at the first write and closed once the
    outcome is stored (``draft._deferred``)."""

    def __init__(self) -> None:
        self._stack = ExitStack()
        self.pending: d._Pending | None = None

    def ensure(self) -> d._Pending:
        if self.pending is None:
            self.pending = self._stack.enter_context(d._deferred())
        return self.pending

    def close(self) -> None:
        self._stack.close()

    def __enter__(self) -> _Defer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@dataclass
class _Tried:
    """One way that was tried: its result and what Finish needs."""

    way: Way
    token: str
    result: Launched | LaunchError
    staged: d.Staged | None
    kind_warnings: tuple[Mapping[str, str], ...]
    t3: bool
    extra: tuple[dict[str, str], ...] = ()

    @property
    def refused_before_run(self) -> bool:
        return isinstance(self.result, LaunchError) and self.result.no_run


@dataclass(frozen=True)
class _Env:
    """What one continuation shares between its steps."""

    ctx: Context
    prep: d.Prepared
    paths: state.StatePaths
    spawn: gate.AgentSpawn
    logger: log.LogWriter
    conn: Any
    check: Any
    row: drafts.Draft
    agent: gate.Agent | None
    last: Run | None
    defer: _Defer
    tty: Tty | None


def _teardown_old(env: _Env, agent: gate.Agent) -> None:
    """Tear the parked agent down before T3 (the lease is checked first). The agent is looked up
    again and must still be parked. A failed teardown refuses the call, nothing written: the row
    would otherwise point at the old agent while a new session runs."""
    draft_id = env.row.draft_id
    fresh = gate.find_agent(env.row, env.spawn)
    if fresh is None:
        return  # gone meanwhile: nothing to tear down
    if fresh.agent_id != agent.agent_id or fresh.status != "parked":
        raise CliError("refused", "the draft is live", reason="live", draft_id=draft_id)
    env.check(env.conn)
    if outcomes.teardown(env.spawn, agent.agent_id, actor=env.prep.actor):
        return
    raise CliError(
        "lower_failed",
        f"agent-spawn teardown {agent.agent_id} failed; the draft is unchanged: run "
        f"`agent-spawn teardown {agent.agent_id}` and continue again",
        details={"tool": "agent-spawn"}, draft_id=draft_id,
    )  # fmt: skip


def _try(env: _Env, way: Way, *, old: gate.Agent | None) -> _Tried:
    """Stage, check, record (T3) and call, for one way. ``old`` is the parked agent a new session
    tears down first (the agent a resume uses for ``way == "resume"``)."""
    prep, row = env.prep, env.row
    token = d.new_hex()
    resume = way == "resume"
    # a resume passes no input; a new session stages the template that applies
    use = prep if resume else replace(prep, template=resolve.check_template(
        prep.config, row.seed.type))  # fmt: skip
    extra: list[dict[str, str]] = []
    if not resume:
        skill = resolve.preflight_skill(prep.config.skill, resolve.plugin_dirs(prep.config))
        extra.extend({"code": w["code"], "message": w["message"]} for w in skill.warnings)
    with ExitStack() as work:
        staged = d._stage(work, use, env.paths, row.draft_id, token, _continuation(row, way))
        spec = d._spec(env.ctx, use, row.draft_id, staged)
        started = time.monotonic()
        try:
            if resume:
                assert old is not None
                kind = session.kind_check_resume(spec, old.agent_id, env.spawn)
            else:
                kind = session.kind_check(spec, env.spawn)
        except LaunchError as err:
            return _Tried(way, token, err, staged, (), False)
        finally:
            d._log(env.logger, "lower_call", tool="agent-spawn", call="kind_check",
                   exit_code=None, draft_id=row.draft_id,
                   duration_ms=int((time.monotonic() - started) * 1000))  # fmt: skip
        if not resume and old is not None:
            _teardown_old(env, old)
        pending = env.defer.ensure()
        transitions.apply(
            env.conn, row.draft_id, "T3", check_lease=env.check, run_token=token,
            headless=prep.headless, clear_agent=not resume,
        )  # fmt: skip
        if row.status not in ("drafting", "ready"):
            d._log_state(env.logger, row.draft_id, row.status, "drafting", "draft_continued")
        after = None
        if resume:  # a run read back from ``show`` must be newer than the one the agent had
            after = env.last.number if env.last is not None and env.last.number else _NEVER_NEW
        result = _call(env, spec, resume_agent=old.agent_id if resume and old else None,
                       after_run=after, pending=pending, before=row, token=token)  # fmt: skip
        if isinstance(result, Launched) and result.forwarded_signal is not None:
            pending.signals.append(result.forwarded_signal)
        if resume and isinstance(result, LaunchError):
            result = _no_agent_error(result)
        return _Tried(way, token, result, staged, kind.warnings, True, tuple(extra))


def _call(
    env: _Env, spec: session.Launch, *, resume_agent: str | None, after_run: int | None,
    pending: d._Pending, before: drafts.Draft, token: str,
) -> Launched | LaunchError:  # fmt: skip
    """``session.launch`` (or the resume). A failure that means "no session was started" puts the
    draft back as it was and raises; a run that may exist is an orphan result."""
    started = time.monotonic()
    spawning: list[bool] = []  # set once agent-spawn is about to start: a run may exist from then

    def before_spawn() -> None:
        pending.raise_if_any()
        spawning.append(True)

    try:
        return session.launch(
            spec, env.spawn, env.paths, tty=env.tty, before_spawn=before_spawn,
            resume_agent=resume_agent, after_run=after_run,
        )  # fmt: skip
    except LaunchError as err:
        return err
    except gate.AgentLookupError as err:  # the session ran; its run could not be found
        return LaunchError(err.code, err.message, no_run=False, details=err.details)
    except d.termios.error as err:  # the terminal snapshot failed: nothing was spawned
        _restore(env.conn, env.check, env.logger, before, token)
        raise usage_error(
            "no_terminal", f"the terminal cannot be used for the session: {err}"
        ) from None
    except (CliError, StateError, ValueError, SignalExit):  # nothing was spawned
        _restore(env.conn, env.check, env.logger, before, token)
        raise
    except OSError:  # restored only when it came before the spawn; after it a run may exist
        if not spawning:
            _restore(env.conn, env.check, env.logger, before, token)
        raise
    finally:
        d._log(env.logger, "lower_call", tool="agent-spawn",
               call="resume" if resume_agent else "launch", exit_code=None,
               draft_id=before.draft_id,
               duration_ms=int((time.monotonic() - started) * 1000))  # fmt: skip


# --- the run ---------------------------------------------------------------------------------


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    base = ctx.config()
    warnings = _sibling_warnings(ctx)
    return d._logged(
        ctx, lambda paths, logger, trace: _run(ctx, args, base, warnings, paths, logger, trace)
    )


def _dry_run(ctx: Context, args: argparse.Namespace, spawn: gate.AgentSpawn,
             warnings: list[dict[str, str]]) -> Outcome:  # fmt: skip
    """The gate's first read and both refusals, no lease; nothing is written or launched."""
    with ExitStack() as stack:
        store = stack.enter_context(state.open_store(ctx.env))
        entered = gate.enter(
            store, args.continue_id, gate.Request("continue"), spawn=spawn,
            opener=lambda: state.open_store(ctx.env), take_lease=False,
        )  # fmt: skip
    row = entered.row
    doc = d._document(d._summary(row), None, d._merge(warnings), dry_run=True)
    text = f"dry run: draft {row.draft_id} passed the gate, nothing launched\n"
    return Outcome(doc, text)


def _run(
    ctx: Context, args: argparse.Namespace, base: Config, warnings: list[dict[str, str]],
    paths: state.StatePaths, logger: log.LogWriter, trace: d._Trace,
) -> Outcome:  # fmt: skip
    spawn = d._agent_spawn(ctx, base)
    if args.dry_run:
        return _dry_run(ctx, args, spawn, warnings)
    auditor = audit.open_audit(paths.root)
    with ExitStack() as stack:
        # First in, last out: an async hook is awaited after the lease is released.
        runner = stack.enter_context(
            hooks.HookRunner(
                base.hooks, env=ctx.env, credential_env=base.credential_env, logger=logger
            )
        )
        store = stack.enter_context(state.open_store(ctx.env))
        entered = gate.enter(
            store, args.continue_id, gate.Request("continue"), spawn=spawn,
            opener=lambda: state.open_store(ctx.env), on_event=log.lease_callback(logger),
        )  # fmt: skip
        held = entered.lease
        assert held is not None
        stack.callback(d._release, held, store.conn)  # runs after the renewal thread stopped
        stack.enter_context(held.renewing())
        conn, check = store.conn, held.check_token
        row = entered.row
        trace.draft_id = row.draft_id
        prep = _prepare(ctx, args, base, row, warnings)
        spawn = d._agent_spawn(ctx, prep.config)
        runner.pre(
            "pre-draft", row.draft_id,
            {
                "origin": "headless" if prep.headless else row.origin, "site": row.site,
                "project": row.project, "type": row.type, "mode": prep.mode,
                "skill": prep.config.skill, "has_seed": row.seed.has_seed,
                "seed_bytes": row.seed.seed_bytes, "continue": True,
            },
        )  # fmt: skip

        agent = gate.find_agent(row, spawn)  # an error is exit 12, never "no agent"
        last = _last_run(spawn, agent, row.draft_id)
        defer = stack.enter_context(_Defer())
        tty: Tty | None = None
        adopted = _adoptable(ctx, prep, row, agent, last)
        run_prep = prep
        staged: d.Staged | None = None
        kind_warnings: tuple[Mapping[str, str], ...] = ()
        extra: tuple[dict[str, str], ...] = ()
        t3 = False
        if adopted:
            assert agent is not None and last is not None and row.run_token is not None
            run_headless = last.mode == "headless"
            run_prep = replace(prep, mode="headless" if run_headless else "interactive")
            result: Launched | LaunchError = Launched(agent.agent_id, last, None, "show")
            token = row.run_token
            pending = defer.ensure()
        else:
            way = _choose(row, agent, last)
            if prep.needs_tty and not d.stdio_is_terminal():
                raise usage_error(
                    "no_terminal", "an interactive draft needs a terminal on stdin and stdout"
                )
            tty = stack.enter_context(d.open_tty()) if prep.needs_tty else None
            env = _Env(ctx, prep, paths, spawn, logger, conn, check, row, agent, last, defer, tty)
            old = agent if agent is not None and agent.status == "parked" else None
            tried = _try(env, way, old=old)
            if (
                way == "resume" and tried.refused_before_run and row.artifact is not None
            ):  # a failed resume falls back to the stored artifact, once
                if tried.t3:
                    _restore(conn, check, logger, row, tried.token)
                tried = _try(env, "new", old=old)
            result, staged, kind_warnings, token, t3, extra = (
                tried.result, tried.staged, tried.kind_warnings, tried.token, tried.t3,
                tried.extra,
            )  # fmt: skip
            run_headless = prep.headless
            pending = defer.ensure()

        if isinstance(result, Launched):
            run = result.run
            d._log(
                logger, "session", draft_id=row.draft_id, agent_id=result.agent_id,
                phase=run.phase, outcome=run.outcome, end_reason=run.end_reason,
            )  # fmt: skip
        after_row: drafts.Draft | None = None
        settled = outcomes.settle(
            conn, row.draft_id, result, run_token=token, headless=run_headless,
            cap=prep.config.artifact_bytes, title_chars=prep.config.title_chars,
            check_lease=check, new_draft=False, spawn=spawn, actor=prep.actor,
        )  # fmt: skip
        if settled.outcome.action == "pre_run":
            if t3:
                _restore(conn, check, logger, row, token)
            final = _pre_run_error(settled, row.draft_id)
            defer.close()
        else:
            after = settled.applied.draft if settled.applied is not None else None
            notice = d._record(
                ctx,
                run_prep,
                auditor,
                logger,
                trace,
                row.draft_id,
                result,
                settled,
                after,
                prior="ready" if row.status == "ready" else "drafting",
            )
            defer.close()
            final = d._finish(
                ctx, args, run_prep, paths, trace, row.draft_id, result, settled, after, staged,
                (*kind_warnings, *extra), notice, runner,
            )  # fmt: skip
            after_row = after
        pending.raise_if_any()
    # The lease is released here, as the review offer needs; a returned error is raised only now,
    # so the async hooks were joined rather than cancelled.
    if isinstance(final, CliError):
        raise final
    assert isinstance(final, Outcome)
    if after_row is not None and after_row.status == "ready":
        follow_up = d.offer_review(
            draft_id=row.draft_id, mode=run_prep.mode, json=ctx.json,
            result_file=args.result_file, no_review=args.no_review, ctx=ctx,
        )  # fmt: skip
        if follow_up is not None:
            final = replace(final, follow_up=follow_up)
    return final


def _adoptable(
    ctx: Context, prep: d.Prepared, row: drafts.Draft, agent: gate.Agent | None, last: Run | None
) -> bool:
    """Step 2: an orphan whose parked agent's last run finished with a real report, and whose
    artifact echoes the row's token. A token that differs is not ours: fall through."""
    if row.status != "drafting" or last is None or agent is None or row.run_token is None:
        return False
    if not _finished_report(last):
        return False
    got = outcomes.read_content(
        last, draft_id=row.draft_id, run_token=row.run_token, cap=prep.config.artifact_bytes,
        title_chars=prep.config.title_chars, project=row.project,
    )  # fmt: skip
    return not (
        isinstance(got, outcomes.Outcome)
        and got.failure is not None
        and got.failure.detail == "run_token"
    )


def _pre_run_error(settled: outcomes.Settled, draft_id: str) -> CliError:
    """The error of a continuation that ended before any run: the draft is as it was."""
    err = settled.outcome.error()
    assert err is not None
    message = err.message
    agent_id = settled.outcome.agent_id
    if "teardown_failed" in settled.warnings and agent_id is not None:
        message = (
            f"{message}; agent-spawn teardown {agent_id} failed: run "
            f"`agent-spawn teardown {agent_id}` to retry"
        )
    return CliError(err.code, message, reason=err.reason, details=err.details, draft_id=draft_id)
