"""The sprint step and the sprint-only run of ``create`` (interface: Sprint step; issue #39).

Three parts:

* :func:`resolve` turns the selector (``open``, ``next`` or an id) and the board into one sprint
  with ticketctl's rules (``sprints list`` and ``sprints show``). It runs before the review screen
  (Create order, step 2), so a missing, closed or ambiguous sprint ends the call before anything is
  asked or written.
* :func:`after_create` is the sprint step of a full create (and of ``accept``): ``sprint add``
  dry-run, then ``--yes --expect-plan`` with its own audit ``attempted`` record. The human's yes on
  the create screen covers it. It never raises for a failed step: it answers with :class:`Ended`
  and the caller turns a failure into exit 12 ``partial`` with the key.
* :func:`only` is the sprint-only run: a short screen, the prompt ``Add KEY to sprint? [y/N]`` and
  the same write.

The write follows the same rules as the create write (``create.write_step``): the audit record is
written before the call (``CreateCall.open_write``: signals are deferred from there), the call is
never repeated when its outcome is not known, every definite failure ends the write window
(``end_write``), and provider text (a sprint name, a hook's reason, a warning) reaches the screen
only through the gutter zone and never an argv, an environment, the audit or the log.
"""

from __future__ import annotations

import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from . import audit, drafts, transitions
from . import ticketctl_client as tc
from .drafts import Draft
from .errors import CliError, usage_error
from .finish import CreateCall, OpenRecord
from .grammars import MAX_DECISION_IDS
from .lease import Lease
from .records import RecordInvalid
from .review import Item, build_items, render_screen
from .runtime import Outcome
from .sanitize import sanitize
from .state import StateError
from .terminal import (
    SignalExit,
    Tty,
    read_answer,
    signal_exit,
    terminal_session,
    window_size,
)

LIST_LIMIT = 500
"""``sprints list --limit``: ``next`` needs every future sprint (no truncation flag exists)."""
OVERRIDE_PROMPT = "A hook asked for review. Override and create? [y/N]"
"""The escalation question; the same closed text covers ``pre-sprint`` (interface: Escalation)."""
MAX_WRITES = 3
"""One step writes at most three times: the plan, one re-plan after ``stale_ticket`` and one
override of an escalation."""
_FAILED_CODES = frozenset(
    {
        "vetoed",
        "lower_failed",
        "escalated",
        "ambiguous",
        "blocked",
        "internal",
        "tool_missing",
        "sprint_closed",
        "stale_ticket",
    }
)
_RECORD_ERRORS = (StateError, ValueError, TypeError, sqlite3.Error, OSError)


# --- resolution ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    """A sprint chosen by ``resolve``. ``name`` is provider text (sanitized by the client)."""

    selector: str
    id: int
    name: str
    board: str | None
    """The board the human gave (an id or a name), or ``None``; never ticketctl's own number."""


def _no_sprint(what: str) -> CliError:
    return CliError("refused", what, reason="no_sprint")


def _start(sprint: tc.Sprint) -> datetime | None:
    if sprint.start is None:
        return None
    try:
        when = datetime.fromisoformat(sprint.start)
    except ValueError:
        raise CliError(
            "lower_failed",
            "ticketctl gave a sprint start that is not a date",
            details={"tool": "ticketctl"},
        ) from None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _candidate(sprint: tc.Sprint) -> str:
    return f"{sprint.id}: {sprint.name}"[:256]


def resolve(
    client: tc.Client, *, selector: str, board: str | None, site: str, project: str
) -> Resolved:
    """The sprint of ``selector`` (``open``, ``next`` or an id) with ticketctl's rules.

    ``open`` is the single active sprint (none: exit 20 ``no_sprint``, several: exit 21 with the
    candidates); ``next`` is the future sprint with the earliest start, else the lowest id (none:
    exit 20 ``no_sprint``); an id must exist and not be closed (exit 20 ``no_sprint`` or
    ``sprint_closed``). A list that may have been cut at the limit never decides ``open`` or
    ``next``: exit 12 ``lower_failed``.
    """
    if selector in ("open", "next"):
        state = "active" if selector == "open" else "future"
        listed = client.sprints_list(
            site=site, project=project, state=state, board=board, limit=LIST_LIMIT
        )
        if len(listed) >= LIST_LIMIT:
            raise CliError(
                "lower_failed",
                f"the list of {state} sprints may be cut off; give the sprint's id with --sprint",
                details={"tool": "ticketctl"},
            )
        found = [s for s in listed if s.state == state]
        if not found:
            raise _no_sprint(f"there is no {state} sprint")
        if selector == "open":
            if len(found) > 1:
                raise CliError(
                    "ambiguous",
                    "several sprints are active; give one with --sprint ID",
                    details={"candidates": [_candidate(s) for s in found[:200]]},
                )
            chosen = found[0]
        else:
            dated = [(when, s.id, s) for s in found if (when := _start(s)) is not None]
            chosen = (
                min(dated, key=lambda d: (d[0], d[1]))[2]
                if dated
                else min(found, key=lambda s: s.id)
            )
        return Resolved(selector, chosen.id, chosen.name, board)
    one = client.sprints_show(int(selector), site=site, project=project)
    if one is None:
        raise _no_sprint("there is no such sprint")
    if one.state == "closed":
        raise CliError("refused", "the sprint is closed", reason="sprint_closed")
    return Resolved(selector, one.id, one.name, board)


# --- the step -----------------------------------------------------------------------------


@dataclass
class Session:
    """What a sprint step needs from its call (built by ``create``)."""

    call: CreateCall
    client: tc.Client
    conn: sqlite3.Connection
    check_lease: Any  # transitions.apply's check_lease
    lease: Lease | None
    tty: Tty | None
    actor: str
    draft_id: str


@dataclass(frozen=True)
class Target:
    """The ticket and the sprint the step works on."""

    key: str
    url: str
    site: str
    project: str
    resolved: Resolved


@dataclass(frozen=True)
class Ended:
    """How a step ended. ``error`` is set when ``step`` is ``failed`` (ticketctl's mapped error).

    ``sent`` is false when no ``sprint add --yes`` call was started (the plan failed, or the audit
    record could not be written). ``recorded`` is false when the draft row could not be updated
    (a lost lease, a busy database): the sprint step then still says what happened.
    """

    step: str
    error: CliError | None = None
    sent: bool = True
    recorded: bool = True
    unchanged: bool = False
    stage: str = "sprint_add"
    """The call that failed, as ``details.step`` names it: ``sprint_dry_run`` or ``sprint_add``."""


def _log_state(s: Session, before: str, after: str, why: str) -> None:
    logger = s.call.logger
    if logger is None or before == after:
        return
    try:
        logger.try_append(
            "draft_state",
            level="info",
            draft_id=s.draft_id,
            reason=why,
            to=after,
            **{"from": before},
        )
    except RecordInvalid:
        pass


def _record(s: Session, t: Target, step: str, *, full: bool) -> bool:
    """T16 (a failed step of a full create) or T17: the row says how the step ended."""
    inputs: dict[str, Any] = {
        "sprint_id": str(t.resolved.id),
        "sprint_name": t.resolved.name,
        "board": t.resolved.board,
        "selector": t.resolved.selector,
    }
    try:
        before = drafts.get_draft(s.conn, s.draft_id)
        if before is not None and before.status == "links_failed":
            # a sprint-only run on a links_failed draft: T17's record, the status through
            # rest_status as T23 does (the sprint is still under its freeze)
            applied = transitions.apply(
                s.conn,
                s.draft_id,
                "T23",
                check_lease=s.check_lease,
                sprint={
                    "step": "done" if step == "done" else "failed",
                    "sprint_id": inputs["sprint_id"],
                    "sprint_name": inputs["sprint_name"],
                    "board": inputs["board"],
                    "selector": inputs["selector"],
                },
            )
        elif full and step == "failed":
            applied = transitions.apply(
                s.conn, s.draft_id, "T16", check_lease=s.check_lease, step="failed", **inputs
            )
        else:
            applied = transitions.apply(
                s.conn,
                s.draft_id,
                "T17",
                check_lease=s.check_lease,
                succeeded=step == "done",
                **inputs,
            )
    except _RECORD_ERRORS:
        s.call.note("sprint_step_not_recorded")
        return False
    if before is not None and applied.draft is not None:
        _log_state(s, before.status, applied.draft.status, f"sprint_{step}")
    return True


def _decision_ids(call: CreateCall, escalation: tc.Escalation | None) -> tuple[str, ...] | None:
    if escalation is None:
        return None
    merged = dict.fromkeys((*call.decision_ids, *escalation.decision_ids))
    return tuple(merged)[:MAX_DECISION_IDS]


def _quoted(text: str) -> str:
    one_line = " ".join(sanitize(text).split())
    return '"' + one_line.replace("\\", "\\\\").replace('"', '\\"') + '"'


def facts(t: Target, plan_sha256: str | None) -> list[str]:
    """The fact rows of a sprint screen: closed text and validated values only."""
    board = f" board {_quoted(t.resolved.board)}" if t.resolved.board is not None else ""
    return [
        f"site: {t.site}",
        f"project: {t.project}",
        f"ticket: {t.key}",
        f"sprint: id {t.resolved.id}{board}",
        f"plan: {plan_sha256 or 'none'}",
    ]


_END_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


@contextmanager
def _end_wait_on_term(call: CreateCall) -> Iterator[None]:
    """While signals are deferred (a landed ticket), SIGTERM and SIGHUP end the question.

    The handler remembers the signal as the deferral does and then raises, so the blocked read
    returns; the caller treats it as a decline. Ctrl-C stays deferred (only remembered).
    """
    if not call.deferring or threading.current_thread() is not threading.main_thread():
        yield
        return

    def end(signum: int, frame: Any) -> None:
        call.remember(signum, frame)
        raise signal_exit(signum)

    previous = {sig: signal.signal(sig, end) for sig in _END_SIGNALS}
    try:
        yield
    finally:
        _restore(list(previous.items()))


def _restore(handlers: list[tuple[int, Any]]) -> None:
    """Put every handler back, even when restoring an earlier one raised (a signal landed)."""
    if not handlers:
        return
    (sig, old), rest = handlers[0], handlers[1:]
    try:
        signal.signal(sig, old)
    finally:
        _restore(rest)


class _Asker(Protocol):
    """What a write screen needs of its session: the call, the terminal and the lease."""

    call: CreateCall
    tty: Tty | None
    lease: Lease | None


def _ask(s: _Asker, items: Sequence[Item], rows_of_facts: Sequence[str], prompt: str) -> bool:
    """Draw the screen and read one answer; ``y`` or ``yes`` only for a screen that showed all.

    A size change since the draw drops the answer and draws again; a refused or cut layout offers
    no ``y``; anything else declines. A SIGTERM or SIGHUP remembered meanwhile ends the wait as a
    decline.
    """
    tty = s.tty
    if tty is None:
        return False
    lease = s.lease
    try:
        with (
            lease.renewing() if lease is not None else nullcontext(),
            terminal_session(tty),
            _end_wait_on_term(s.call),
        ):
            while True:
                size = window_size(tty)
                rows, cols = size
                drawn = render_screen(
                    tty, items, rows_of_facts, lambda _cut: prompt, rows=rows, cols=cols
                )
                answer = read_answer(tty, drawn.prompt)
                if window_size(tty) == size:
                    break
    except SignalExit as exc:
        if exc.signum in _END_SIGNALS and s.call.deferring:
            return False
        raise
    return answer in ("y", "yes") and not drawn.refused and drawn.cut == 0


ask = _ask
"""The one question of a write screen (the link step asks through it as well)."""
decision_ids = _decision_ids
"""The audit ids of an override record (the link step uses the same rule)."""


def _ask_override(s: Session, t: Target, plan_sha256: str, escalation: tc.Escalation) -> bool:
    items = [
        item
        for item in build_items(
            title="", body="", reason=escalation.reason or None, hooks=escalation.hooks
        )
        if item.label in ("reason", "hooks")
    ]
    return _ask(s, items, facts(t, plan_sha256), OVERRIDE_PROMPT)


def _open(
    s: Session, t: Target, plan: tc.Plan, escalation: tc.Escalation | None
) -> OpenRecord | CliError:
    """The audit ``attempted`` record (signals deferred from here), or the error of a refusal."""
    inputs = {
        "draft_id": s.draft_id,
        "plan_sha256": plan.plan_sha256,
        "override_escalation": "ticketctl" if escalation is not None else None,
    }
    try:
        return s.call.open_write(
            "sprint_add",
            f"{t.site}/{t.project}",
            inputs,
            decision_ids=_decision_ids(s.call, escalation),
        )
    except audit.AuditWriteError:
        return CliError("internal", "the audit record could not be written; nothing was sent")
    except RecordInvalid:
        return CliError("internal", "the audit record was refused; nothing was sent")


def _write_loop(s: Session, t: Target, plan: tc.Plan, *, full: bool) -> Ended:
    call = s.call
    stale_used = False
    escalation: tc.Escalation | None = None
    sent = False
    overridden: CliError | None = None  # the escalation the human overrode
    for _ in range(MAX_WRITES):
        opened = _open(s, t, plan, escalation)
        if isinstance(opened, CliError):
            call.sprint_step = "failed"
            recorded = _record(s, t, "failed", full=full) if sent else True
            return Ended("failed", opened, sent=sent, recorded=recorded)
        record = opened
        call.sprint_ran = True
        call.mark_sent(record)
        sent = True
        started = time.monotonic()
        lease = s.lease
        try:
            with lease.renewing() if lease is not None else nullcontext():
                written = s.client.sprint_add_write(
                    t.key,
                    sprint_id=t.resolved.id,
                    site=t.site,
                    actor=s.actor,
                    expect_plan=plan.plan_sha256,
                    board=t.resolved.board,
                    decision_ids=escalation.decision_ids if escalation is not None else (),
                    override_escalation=escalation is not None,
                )
        except CliError as exc:  # the request failed its grammar: nothing was sent
            call.answer(record, "failed", code="internal")
            call.sprint_step = "failed"
            recorded = _record(s, t, "failed", full=full)
            call.end_write(record)
            return Ended("failed", exc, recorded=recorded)
        _log_lower_call(s, started, written.step == "done")
        if written.step == "done":
            call.answer(
                record, "done", key=t.key, ticketctl_attempt_id=written.ticketctl_attempt_id
            )
            call.sprint_step = "done"
            return Ended("done", recorded=_record(s, t, "done", full=full))
        if written.step == "unknown":  # never repeated; the record stays open as `unknown`
            call.answer(record, "unknown", ticketctl_attempt_id=written.ticketctl_attempt_id)
            call.sprint_step = "failed"
            recorded = _record(s, t, "failed", full=full)
            return Ended("failed", written.error, recorded=recorded)
        code = written.kind if written.kind in _FAILED_CODES else "lower_failed"
        call.answer(record, "failed", ticketctl_attempt_id=written.ticketctl_attempt_id, code=code)
        if written.step == "stale" and not stale_used:
            stale_used = True
            call.end_write(record)  # a definite answer: nothing was written
            try:
                replanned = s.client.sprint_add_plan(
                    t.key,
                    sprint_id=t.resolved.id,
                    site=t.site,
                    actor=s.actor,
                    board=t.resolved.board,
                )
            except CliError as exc:
                call.sprint_step = "failed"
                return Ended(
                    "failed",
                    exc,
                    recorded=_record(s, t, "failed", full=full),
                    stage="sprint_dry_run",
                )
            if replanned.steps_empty:  # the ticket is in the sprint by now
                call.sprint_step = "done"
                return Ended("done", recorded=_record(s, t, "done", full=full), unchanged=True)
            if overridden is not None:  # the human never saw this plan: no override against it
                call.sprint_step = "failed"
                return Ended("failed", overridden, recorded=_record(s, t, "failed", full=full))
            plan = replanned
            continue
        if (
            written.step == "escalated"
            and written.escalation is not None
            and escalation is None
            and s.tty is not None
        ):
            call.end_write(record)
            try:
                answered = _ask_override(s, t, plan.plan_sha256, written.escalation)
            except BaseException:  # a signal at the question: the step did not finish
                call.sprint_step = "failed"
                _record(s, t, "failed", full=full)
                raise
            if answered:
                escalation = written.escalation
                overridden = written.error
                continue
            call.sprint_step = "failed"
            return Ended("failed", written.error, recorded=_record(s, t, "failed", full=full))
        call.sprint_step = "failed"
        recorded = _record(s, t, "failed", full=full)
        call.end_write(record)  # a signal remembered meanwhile is raised here: nothing landed
        return Ended("failed", written.error, recorded=recorded)
    call.sprint_step = "failed"  # pragma: no cover - the loop returns before this
    return Ended("failed", CliError("internal", "the sprint step ended without a result"))


def _log_lower_call(s: Session, started: float, done: bool) -> None:
    logger = s.call.logger
    if logger is None:
        return
    try:
        logger.try_append(
            "lower_call",
            level="info",
            tool="ticketctl",
            call="sprint_add",
            exit_code=0 if done else None,  # the client maps the answer: no raw exit code here
            duration_ms=int((time.monotonic() - started) * 1000),
            draft_id=s.draft_id,
        )
    except RecordInvalid:
        pass


def after_create(s: Session, t: Target) -> Ended:
    """The sprint step of a full create: plan, then write. Never raises for a failed step."""
    s.call.sprint_ran = True
    try:
        plan = s.client.sprint_add_plan(
            t.key, sprint_id=t.resolved.id, site=t.site, actor=s.actor, board=t.resolved.board
        )
    except CliError as exc:
        s.call.sprint_step = "failed"
        return Ended(
            "failed",
            exc,
            sent=False,
            recorded=_record(s, t, "failed", full=True),
            stage="sprint_dry_run",
        )
    if plan.steps_empty:  # already in the sprint
        s.call.sprint_step = "done"
        return Ended("done", recorded=_record(s, t, "done", full=True), unchanged=True)
    return _write_loop(s, t, plan, full=True)


# --- the sprint-only run --------------------------------------------------------------------


def check_flags(args: Any, row: Draft) -> None:
    """A sprint-only run takes ``--sprint``, ``--board``, ``--site``, ``--project`` (the stored
    value), ``--dry-run`` and the global flags; any other flag is exit 2 ``invalid_combination``."""
    other = (
        args.type,
        args.parent,
        args.assign,
        args.ticket_label,
        args.set_fields,
    )
    if any(v is not None for v in other) or args.again:
        raise usage_error(
            "invalid_combination", "a sprint-only run takes --sprint and --board only"
        )
    if (args.project is not None and args.project != row.project) or (
        args.site is not None and args.site != row.site
    ):
        raise usage_error(
            "invalid_combination", "a sprint-only run cannot change the site or the project"
        )


def _result_doc(
    s: Session,
    row: Draft,
    t: Target,
    *,
    dry_run: bool,
    warnings: Sequence[str] = (),
    ticket: bool = True,
) -> dict[str, Any]:
    shown = drafts.draft_json(row)
    return {
        "draft": {
            **{k: shown[k] for k in ("draft_id", "status", "origin", "site", "project", "type")},
            "created_key": row.created_key,
            "created_url": row.created_url,
            "attempts": shown["attempts"],
        },
        "ticket": {"key": t.key, "url": t.url, "reused": False} if ticket else None,
        "sprint_step": row.sprint.step,
        "link_step": drafts.link_aggregate(row.links),
        "links": shown["links"],
        "sprint": {
            "selector": t.resolved.selector,
            "id": str(t.resolved.id),
            "name": t.resolved.name,
            "board": t.resolved.board,
            "step": row.sprint.step,
        },
        "attempt": None,
        "dry_run": dry_run,
        "plan": None,
        "warnings": [{"code": c} for c in warnings][:100],
    }


def _facts_text(t: Target, plan: tc.Plan) -> str:
    lines = ["state: sprint_only", *facts(t, plan.plan_sha256)]
    lines.append("sprint name: " + " ".join(sanitize(t.resolved.name).split()))
    if plan.steps_empty:
        lines.append("the ticket is already in the sprint")
    lines += [f"warning: {' '.join(sanitize(w).split())}" for w in plan.warnings]
    return "\n".join(lines) + "\n"


def only(
    s: Session,
    row: Draft,
    *,
    selector: str,
    board: str | None,
    dry_run: bool,
    declined: Callable[[dict[str, Any]], CliError],
) -> Outcome:
    """The sprint-only run on a ``created`` or ``sprint_failed`` draft (T17).

    ``declined`` builds the exit 20 error from the result document. The sprint is resolved and
    the plan read first (a failure there is an error before any write: nothing changes, no hook
    runs). An empty plan records ``done`` with no question. Only ``y`` or ``yes`` runs the write.
    """
    assert row.created_key is not None and row.created_url is not None
    call = s.call
    call.ticket_key = row.created_key
    resolved = resolve(s.client, selector=selector, board=board, site=row.site, project=row.project)
    t = Target(row.created_key, row.created_url, row.site, row.project, resolved)
    plan = s.client.sprint_add_plan(
        t.key, sprint_id=resolved.id, site=t.site, actor=s.actor, board=board
    )
    if dry_run:
        return Outcome(
            result=_result_doc(s, row, t, dry_run=True, warnings=plan.warnings),
            text=_facts_text(t, plan),
        )
    if plan.steps_empty:
        call.sprint_ran = True
        call.sprint_step = "done"
        return _finished(s, t, Ended("done", recorded=_record(s, t, "done", full=False)), plan)
    items = [Item("url", t.url), Item("sprint", resolved.name)]
    if board is not None:
        items.append(Item("board", board))
    if plan.warnings:
        items.append(Item("warnings", "\n".join(plan.warnings)))
    if not _ask(s, items, facts(t, plan.plan_sha256), f"Add {t.key} to sprint? [y/N]"):
        raise declined(_result_doc(s, row, t, dry_run=False, warnings=plan.warnings))
    ended = _write_loop(s, t, plan, full=False)
    return _finished(s, t, ended, plan)


def _finished(s: Session, t: Target, ended: Ended, plan: tc.Plan) -> Outcome:
    row = drafts.get_draft(s.conn, s.draft_id)
    assert row is not None
    doc = _result_doc(s, row, t, dry_run=False, warnings=plan.warnings)
    if ended.step == "failed":
        err = ended.error or CliError("internal", "the sprint step failed")
        err.draft_id = s.draft_id
        err.result = doc
        raise err
    if not ended.recorded:
        raise CliError(
            "unavailable",
            f"the ticket {sanitize(t.key)} was added to the sprint but the draft could not be "
            "updated",
            details={"key": t.key},
            draft_id=s.draft_id,
            result=doc,
        )
    lines = [sanitize(t.key), sanitize(t.url), "sprint: done"]
    if ended.unchanged or plan.steps_empty:
        lines.append("the ticket was already in the sprint")
    return Outcome(result=doc, text="\n".join(lines) + "\n")
