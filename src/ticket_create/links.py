"""The link step and the link-only run of ``create`` (interface: Link step; issue #50, D-38).

A link is a write to a second, existing ticket that a model may have proposed. The rules are
closed (no config key relaxes them) and this module is where they live:

* the ``--link`` values (:func:`from_flags`; the grammar is ``grammars.link_flag``), the merge
  of a call's links with the stored ones (:func:`merge`: a ``done`` link stays, because
  ``link remove`` is out of scope);
* the read of every other ticket (:func:`read_others`, one round, at most 5 reads in one budget of
  60 seconds): its type and title are shown above the line and compared again right before its
  write, so a changed ticket is never written to on the strength of an old screen;
* the plan check (:func:`check_plan`): a ``link add`` plan that differs from the draft's link in
  anything but the case of the type sends nothing;
* :func:`after_create`, the step of a full create (and of ``accept``): per link a re-read, a
  dry-run, the audit ``attempted`` record, the lease freshness check and ``link add --yes
  --expect-plan``; the first link that is not done ends the step and the later ones stay
  ``pending``;
* :func:`only`, the link-only run with its own screen and the question ``Add N link(s) to KEY?``.

Hard rules (a test scans for them): ``link remove`` is never built (the client has no method for
it), ``--yes`` is added only by the write call after the human's answer, an unknown outcome is
never sent again, the type travels only as ``--type=T`` and is never recorded (the audit has its
sha256), and provider text (a title, a phrase, a hook's reason) reaches a row only through the
gutter zone.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any

from . import audit, drafts, slot, sprint, transitions
from . import ticketctl_client as tc
from .drafts import Draft, Link, same_link
from .errors import CliError, invalid_argument, usage_error
from .finish import CreateCall, OpenRecord
from .lease import Lease
from .records import RecordInvalid
from .review import Item, link_item_text
from .runtime import Outcome
from .sanitize import sanitize
from .state import StateError
from .terminal import Tty

LINKS_MAX = drafts.LINKS_MAX
READ_BUDGET = 60.0
"""Seconds one round of reads (at most 5 tickets) may take altogether."""
STAGES = frozenset({"link_dry_run", "link_add"})
"""The ``details.step`` of a failed link: the plan call or the write."""
MAX_WRITES = 3
"""One link writes at most three times: the plan, one re-plan after ``stale_ticket`` and one
override of an escalation."""
OVERRIDE_PROMPT = sprint.OVERRIDE_PROMPT
_RECORD_ERRORS = (StateError, ValueError, TypeError, sqlite3.Error, OSError)
_OTHER_FIELDS = ("key", "type", "title")
_TYPE_MAX = 64
_TITLE_MAX = 255
_clock: Callable[[], float] = time.monotonic
"""The clock the shared budget of a step's re-reads runs on (a test replaces it)."""


# --- the flag, the stored list ---------------------------------------------------------------


def from_flags(given: Sequence[tuple[str, str, str] | None]) -> tuple[Link, ...]:
    """The links of repeated ``--link`` flags: each once, at most 5; ``''`` only alone."""
    if any(g is None for g in given):
        if len(given) != 1:
            raise invalid_argument("--link '' drops the links and is given alone")
        return ()
    out: list[Link] = []
    for g in given:
        assert g is not None
        link = Link(*g)
        if not any(same_link(link, seen) for seen in out):
            out.append(link)
    if len(out) > LINKS_MAX:
        raise invalid_argument(f"--link: at most {LINKS_MAX} links")
    return tuple(out)


def merge(stored: Sequence[Link], given: Sequence[Link]) -> tuple[Link, ...]:
    """The stored links with the call's replacing every one that is not ``done``.

    A ``done`` link stays (a value equal to it is the same link and is not added again); a value
    equal to a stored link that is not done keeps that link (and its step); the rest are new
    (step ``none``). More than 5 in all is exit 2 ``invalid_argument``.
    """
    kept = [link for link in stored if link.step == "done"]
    out = list(kept)
    for g in given:
        if any(same_link(g, k) for k in kept):
            continue
        known = next((s for s in stored if same_link(g, s)), None)
        out.append(known if known is not None else replace(g, step="none"))
    if len(out) > LINKS_MAX:
        raise invalid_argument(f"--link: a draft holds at most {LINKS_MAX} links")
    return tuple(out)


def reset(links: Sequence[Link]) -> tuple[Link, ...]:
    """``--again``: every step ``none`` (a link ``done`` on the earlier ticket is not copied)."""
    return tuple(replace(link, step="none") for link in links)


def aggregate(links: Sequence[Link]) -> str:
    """The draft's ``link_step`` (see ``drafts.link_aggregate``)."""
    return drafts.link_aggregate(links)


def counts(links: Sequence[Link]) -> tuple[int, int]:
    """``(total, done)`` for the ``post-create`` payload: counts only, never a type or a key."""
    return len(links), sum(1 for link in links if link.step == "done")


def type_sha256(link_type: str) -> str:
    return hashlib.sha256(link_type.encode("utf-8")).hexdigest()


def project_differs(link: Link, project: str) -> bool:
    return slot.project_of(link.other) != project


def cross_project(links: Sequence[Link], project: str) -> list[int]:
    """The numbers (from 1) of the links whose other key is not in ``project`` (the warning
    ``link_cross_project``): only a human gives one, the artifact is refused at T5."""
    return [n for n, link in enumerate(links, 1) if project_differs(link, project)]


def audit_link(n: int, link: Link) -> dict[str, Any]:
    """The ``link`` input of a ``link_add`` audit record: the key and a hash, never the type."""
    return {
        "n": n,
        "direction": link.direction,
        "other": link.other,
        "type_sha256": type_sha256(link.type),
    }


def check_stored(links: Sequence[Link]) -> None:
    """A stored link that fails its grammar, or a list over the cap, is exit 1 ``internal``."""
    try:
        drafts._check_links(links)  # the one place that decides what a stored link is
    except ValueError:
        raise CliError(
            "internal", "a stored link does not match its grammar; nothing was sent"
        ) from None


# --- the other tickets -----------------------------------------------------------------------


@dataclass(frozen=True)
class Other:
    """The other ticket as one read showed it: provider text, sanitized and cut by the client."""

    type: str
    title: str

    @property
    def line(self) -> str:
        return f"{self.type}: {self.title}"


def _bounded(value: Other) -> Other:
    return Other(value.type[:_TYPE_MAX], value.title[:_TITLE_MAX])


def read_others(
    client: tc.Client,
    links: Sequence[Link],
    *,
    site: str,
    budget: float = READ_BUDGET,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Other | None, ...]:
    """``get KEY --fields key,type,title`` for each link's other ticket, in link order.

    ``None`` is exit 10 (the ticket does not exist: the caller's ``blocked`` state with the
    reason ``link_not_found``). Any other failure, and a spent ``budget``, is a ``CliError``
    (exit 12 ``lower_failed``): the screen cannot show what would be written. One ticket is read
    once per round even when two links name it.
    """
    started = clock()
    seen: dict[str, Other | None] = {}
    out: list[Other | None] = []
    for link in links:
        if link.other not in seen:
            left = budget - (clock() - started)
            if left <= 0:
                raise CliError(
                    "lower_failed",
                    "reading the other tickets took too long; nothing was written",
                    details={"tool": "ticketctl"},
                )
            got = client.get(link.other, site=site, fields=_OTHER_FIELDS, timeout=left)
            seen[link.other] = (
                None
                if got is None
                else _bounded(Other(sanitize(got.type or ""), sanitize(got.title or "")))
            )
        out.append(seen[link.other])
    return tuple(out)


def not_found_blocked() -> tc.Blocked:
    """The ``blocked`` state of a link whose other ticket does not exist (exit 10)."""
    return tc.Blocked(
        code="not_found",
        reason="link_not_found",
        message="a link's other ticket does not exist on the site",
    )


def item_texts(links: Sequence[Link], others: Sequence[Other | None]) -> list[str]:
    """The texts of the ``link N`` items: the closed first row, the other ticket's own type and
    title (provider text), and for the first one the fixed glossary row."""
    out: list[str] = []
    for n, link in enumerate(links, 1):
        other = others[n - 1] if n - 1 < len(others) else None
        out.append(
            link_item_text(
                link.type,
                link.direction,
                link.other,
                other.line if other is not None else None,
                first=n == 1,
            )
        )
    return out


def plan_links(
    links: Sequence[Link],
    others: Sequence[Other | None],
    plans: dict[int, tuple[str, str | None]] | None = None,
) -> list[dict[str, Any]]:
    """The ``links`` member of a plan document (provider text: ``other_ticket`` and ``phrase``)."""
    done = plans or {}
    out: list[dict[str, Any]] = []
    for n, link in enumerate(links, 1):
        other = others[n - 1] if n - 1 < len(others) else None
        sha, phrase = done.get(n, (None, None))
        out.append(
            {
                "n": n,
                "type": link.type,
                "direction": link.direction,
                "other": link.other,
                "other_ticket": None
                if other is None
                else {"type": other.type, "title": other.title},
                "plan_sha256": sha,
                "phrase": phrase,
            }
        )
    return out


# --- the plan check --------------------------------------------------------------------------


def check_plan(plan: tc.LinkPlan, link: Link) -> str | None:
    """``None`` when a non-empty ``link add`` plan agrees with the draft's link, else a closed
    reason. The plan must be one ``add_link`` step whose direction and other key equal the stored
    values and whose ``link_type`` (the provider's canonical name of the matched type) equals the
    stored type after case folding. Anything else sends nothing."""
    if plan.plan.action != "link_add":
        return "the plan is not a link add"
    steps = plan.plan.steps
    if len(steps) != 1:
        return "the plan has not exactly one step"
    step = steps[0]
    if step.get("kind") != "add_link":
        return "the plan step is not an add_link"
    if step.get("direction") != link.direction or step.get("other") != link.other:
        return "the plan names another direction or ticket"
    canonical = step.get("link_type")
    if not isinstance(canonical, str) or canonical.casefold() != link.type.casefold():
        return "the plan names another link type"
    return None


# --- the step --------------------------------------------------------------------------------


@dataclass
class Session:
    """What a link step needs from its call (built by ``create``)."""

    call: CreateCall
    client: tc.Client
    conn: sqlite3.Connection
    check_lease: Any  # transitions.apply's check_lease
    lease: Lease | None
    tty: Tty | None
    actor: str
    draft_id: str
    site: str
    project: str
    key: str
    url: str


@dataclass(frozen=True)
class Ended:
    """How the step ended. ``error`` is set when ``step`` is ``failed``.

    ``stage`` is the call that failed as ``details.step`` names it (``link_dry_run`` or
    ``link_add``); ``recorded`` is false when the draft row could not be updated; ``n`` is the
    number of the link the step stopped at.
    """

    step: str
    error: CliError | None = None
    stage: str = "link_add"
    recorded: bool = True
    n: int | None = None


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


def _log_lower_call(s: Session, started: float, done: bool) -> None:
    logger = s.call.logger
    if logger is None:
        return
    try:
        logger.try_append(
            "lower_call",
            level="info",
            tool="ticketctl",
            call="link_add",
            exit_code=0 if done else None,  # the client maps the answer: no raw exit code here
            duration_ms=int((time.monotonic() - started) * 1000),
            draft_id=s.draft_id,
        )
    except RecordInvalid:
        pass


def _refresh_counts(s: Session) -> None:
    row = drafts.get_draft(s.conn, s.draft_id)
    if row is not None:
        s.call.links_total, s.call.links_done = counts(row.links)


def _record(s: Session, n: int, step: str, *, full: bool) -> bool:
    """T22 (a full create's link) or T23 (a link-only run): the row says how the link ended."""
    try:
        before = drafts.get_draft(s.conn, s.draft_id)
        applied = transitions.apply(
            s.conn,
            s.draft_id,
            "T22" if full else "T23",
            check_lease=s.check_lease,
            n=n,
            step=step,
        )
    except _RECORD_ERRORS:
        s.call.note("link_step_not_recorded")
        return False
    if before is not None and applied.draft is not None:
        s.call.links_total, s.call.links_done = counts(applied.draft.links)
    return True


def _log_end(s: Session, before: str, why_done: bool) -> None:
    row = drafts.get_draft(s.conn, s.draft_id)
    if row is not None:
        _log_state(s, before, row.status, "links_done" if why_done else "links_failed")


def _open(
    s: Session, n: int, link: Link, plan: tc.LinkPlan, escalation: tc.Escalation | None
) -> OpenRecord | CliError:
    """The audit ``attempted`` record (signals deferred from here), or the error of a refusal."""
    inputs = {
        "draft_id": s.draft_id,
        "plan_sha256": plan.plan.plan_sha256,
        "override_escalation": "ticketctl" if escalation is not None else None,
        "link": audit_link(n, link),
    }
    try:
        return s.call.open_write(
            "link_add",
            f"{s.site}/{s.project}",
            inputs,
            decision_ids=sprint.decision_ids(s.call, escalation),
        )
    except audit.AuditWriteError:
        return CliError("internal", "the audit record could not be written; nothing was sent")
    except RecordInvalid:
        return CliError("internal", "the audit record was refused; nothing was sent")


def _facts(s: Session, n: int, total: int, plan_sha256: str | None) -> list[str]:
    return [
        f"site: {s.site}",
        f"project: {s.project}",
        f"ticket: {s.key}",
        f"links: {total}",
        f"plan: {plan_sha256 or 'none'}",
    ]


def _ask_override(
    s: Session, n: int, total: int, other: str, plan_sha256: str, escalation: tc.Escalation
) -> bool:
    """The escalation question of ``pre-link``: the screen holds the hook names, the reason and an
    item ``link`` with the text ``N of M KEY`` (closed text and a validated key)."""
    from .review import build_items

    items = [
        item
        for item in build_items(
            title="", body="", reason=escalation.reason or None, hooks=escalation.hooks
        )
        if item.label in ("reason", "hooks")
    ]
    items.append(Item("link", f"{n} of {total} {other}"))
    return sprint.ask(s, items, _facts(s, n, total, plan_sha256), OVERRIDE_PROMPT)


def _fail(
    s: Session, n: int, error: CliError, *, stage: str, full: bool, record: bool = True
) -> Ended:
    recorded = _record(s, n, "failed", full=full) if record else True
    return Ended("failed", error, stage=stage, recorded=recorded, n=n)


def _fail_sent(s: Session, n: int, error: CliError, *, stage: str, full: bool) -> Ended:
    """A failure after the write was sent. In a link-only run it is exit 12 ``partial`` (as a
    full create's is): the lower exit does not pass through, the details carry the key and the
    step."""
    ended = _fail(s, n, error, stage=stage, full=full)
    if full or error.code == "partial":
        return ended
    row = drafts.get_draft(s.conn, s.draft_id)
    why = error.reason or error.code
    partial = link_partial(s.key, row.links if row is not None else (), why, error.details, stage)
    return replace(ended, error=partial)


def _prepare(
    s: Session,
    n: int,
    link: Link,
    shown: Other | None,
    *,
    reread: bool,
    budget: float = READ_BUDGET,
) -> tc.LinkPlan | CliError:
    """The re-read of the other ticket and the dry-run, both before anything is sent.

    Any failure, a ticket that changed since the screen and a plan that differs from the draft
    are a failed link at ``link_dry_run`` with nothing sent (no ``attempted`` record)."""
    if reread:
        try:
            now = read_others(s.client, [link], site=s.site, budget=budget, clock=_clock)[0]
        except CliError as exc:
            return exc
        if now is None or shown is None or now != shown:
            return CliError(
                "lower_failed",
                "the other ticket changed since the screen; nothing was sent",
                details={"tool": "ticketctl"},
            )
    try:
        plan = s.client.link_add_plan(
            s.key,
            link_type=link.type,
            direction=link.direction,
            other=link.other,
            site=s.site,
            actor=s.actor,
        )
    except CliError as exc:
        return exc
    if plan.empty:
        return plan
    why = check_plan(plan, link)
    if why is not None:
        return CliError(
            "lower_failed",
            f"ticketctl planned a link that differs from the draft's ({why}); nothing was sent",
            details={"tool": "ticketctl"},
        )
    return plan


def _write_loop(
    s: Session,
    n: int,
    total: int,
    link: Link,
    plan: tc.LinkPlan,
    *,
    full: bool,
    before_write: Callable[[], CliError | None] | None = None,
    edit_saved: Callable[[], bool] = lambda: True,
) -> Ended:
    """One link's write: the ``attempted`` record, the lease check, ``link add --yes``, the answer.

    ``full`` is a full create's step (one stale re-plan is allowed, T22) or a link-only run (the
    plan the human saw is the only one: a stale answer ends the link, T23). ``before_write`` runs
    after the first ``attempted`` record and before the write call (the T23 edit of a link-only
    run); an error it returns ends the link with nothing sent. ``edit_saved`` says whether that
    edit is in the row: until it is, a refusal records nothing (the link's number is the
    edited list's, not the stored one's).
    """
    call = s.call
    stale_used = False
    escalation: tc.Escalation | None = None
    overridden: CliError | None = None
    hook = before_write
    for _ in range(MAX_WRITES):
        opened = _open(s, n, link, plan, escalation)
        if isinstance(opened, CliError):
            return _fail(s, n, opened, stage="link_add", full=full, record=edit_saved())
        record = opened
        try:
            refusal = _before_send(s, hook)
        except BaseException:  # a signal: nothing was sent
            call.end_write(record)
            raise
        hook = None
        if refusal is not None:  # nothing was sent: signals work again
            ended = _fail(s, n, refusal, stage="link_add", full=full, record=edit_saved())
            call.end_write(record)
            return ended
        call.mark_sent(record)
        started = time.monotonic()
        try:
            with s.lease.renewing() if s.lease is not None else nullcontext():
                written = s.client.link_add_write(
                    s.key,
                    link_type=link.type,
                    direction=link.direction,
                    other=link.other,
                    site=s.site,
                    actor=s.actor,
                    expect_plan=plan.plan.plan_sha256,
                    decision_ids=escalation.decision_ids if escalation is not None else (),
                    override_escalation=escalation is not None,
                )
        except CliError as exc:  # the request failed its grammar: nothing was sent
            call.answer(record, "failed", code="internal")
            ended = _fail(s, n, exc, stage="link_add", full=full)
            call.end_write(record)
            return ended
        _log_lower_call(s, started, written.step == "done")
        if written.step == "done":
            call.answer(
                record, "done", key=s.key, ticketctl_attempt_id=written.ticketctl_attempt_id
            )
            return Ended("done", recorded=_record(s, n, "done", full=full), n=n)
        if written.step == "unknown":  # never repeated; the record stays open as `unknown`
            call.answer(record, "unknown", ticketctl_attempt_id=written.ticketctl_attempt_id)
            return _fail(s, n, unknown_error(s.key, written.error), stage="link_add", full=full)
        code = written.kind if written.kind in audit.LINK_ADD_FAILED_CODES else "lower_failed"
        call.answer(record, "failed", ticketctl_attempt_id=written.ticketctl_attempt_id, code=code)
        if written.step == "stale" and full and not stale_used:
            stale_used = True
            call.end_write(record)  # a definite answer: nothing was written
            if overridden is not None:  # the human never saw a new plan: no re-plan, no override
                return _fail_sent(
                    s,
                    n,
                    written.error or CliError("lower_failed", "the ticket changed"),
                    stage="link_add",
                    full=full,
                )
            replanned = _prepare(s, n, link, None, reread=False)
            if isinstance(replanned, CliError):
                return _fail(s, n, replanned, stage="link_dry_run", full=full)
            if replanned.empty:  # the link exists by now
                return Ended("done", recorded=_record(s, n, "done", full=full), n=n)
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
                answered = _ask_override(
                    s, n, total, link.other, plan.plan.plan_sha256, written.escalation
                )
            except BaseException:  # a signal at the question: the link did not finish
                _record(s, n, "failed", full=full)
                raise
            if answered:
                escalation = written.escalation
                overridden = written.error
                continue
            error = written.error or CliError("escalated", "a hook asked for review")
            return _fail_sent(s, n, error, stage="link_add", full=full)
        error = written.error or CliError("lower_failed", "ticketctl did not add the link")
        ended = _fail_sent(s, n, error, stage="link_add", full=full)
        call.end_write(record)  # a signal remembered meanwhile is raised here: nothing landed
        return ended
    return _fail(  # pragma: no cover - the loop returns before this
        s,
        n,
        CliError("internal", "the link step ended without a result"),
        stage="link_add",
        full=full,
    )


def _before_send(s: Session, hook: Callable[[], CliError | None] | None) -> CliError | None:
    """After the ``attempted`` record and before the call: the T23 edit of a link-only run, then
    the lease freshness check. An error means nothing was sent."""
    if hook is not None:
        err = hook()
        if err is not None:
            return err
    if s.lease is not None:
        try:
            s.lease.check_fresh()
        except Exception:  # noqa: BLE001 - a lost or stale lease: exit 12 unavailable
            return CliError(
                "unavailable",
                "the draft's lease is stale; nothing was sent",
                reason="locked",
            )
    return None


def link_partial(
    key: str,
    row_links: Sequence[Link],
    why: str,
    extra: Mapping[str, Any] | None,
    stage: str,
    accepted: bool = False,
) -> CliError:
    """Exit 12 ``partial``: the ticket exists and a link step failed. The message names the links
    done and the links not done (the partial-failure report); ``stage`` is ``link_dry_run`` or
    ``link_add``. The details are the closed keys only (never ``hook``: it is ticketctl's)."""
    details: dict[str, Any] = {"key": key, "step": stage}
    for name in ("lower_error", "hook_stderr", "candidates"):
        if extra is not None and name in extra:
            details[name] = extra[name]
    done = [n for n, link in enumerate(row_links, 1) if link.step == "done"]
    rest = [n for n, link in enumerate(row_links, 1) if link.step != "done"]
    subject = (
        f"the existing ticket {sanitize(key)} was recorded"
        if accepted
        else f"the ticket {sanitize(key)} was created"
    )
    report = (
        f"links done: {', '.join(map(str, done)) or 'none'}; not done: {', '.join(map(str, rest))}"
    )
    return CliError(
        "partial",
        f"{subject} but adding a link failed ({why}); {report}; "
        "run create again to retry the link step",
        details=details,
    )


def _signal_partial(s: Session, unsaved: Sequence[Link] | None = None) -> CliError:
    """The partial of a signal. ``unsaved`` is a link-only run's merged list while its ``--link``
    edit is not saved: the stored list would name the links of the old list."""
    row = drafts.get_draft(s.conn, s.draft_id)
    stored = row.links if row is not None else ()
    return link_partial(
        s.key, stored if unsaved is None else unsaved, "a signal arrived", None, "link_add"
    )


def unknown_error(key: str, error: CliError | None) -> CliError:
    """An answer that is not known is exit 12 ``partial`` (the retry reads the ticket first)."""
    details: dict[str, Any] = {"key": key, "step": "link_add"}
    if error is not None and "lower_error" in error.details:
        details["lower_error"] = error.details["lower_error"]
    return CliError(
        "partial",
        f"ticketctl could not tell whether a link of {sanitize(key)} landed; "
        "run create again to read the ticket and retry the link step",
        details=details,
    )


def _step(s: Session, links: Sequence[Link], shown: Sequence[Other | None]) -> Ended:
    call = s.call
    started = _clock()
    for n, link in enumerate(links, 1):
        if link.step != "pending":
            continue
        if call.pending_signal is not None:
            # A signal remembered meanwhile starts no further link write: the rest stay pending.
            return Ended("failed", _signal_partial(s), n=n)
        # The re-reads of one step share one total budget.
        left = READ_BUDGET - (_clock() - started)
        prepared = _prepare(
            s, n, link, shown[n - 1] if n - 1 < len(shown) else None, reread=True, budget=left
        )
        if isinstance(prepared, CliError):
            return _fail(s, n, prepared, stage="link_dry_run", full=True)
        call.link_plans[n] = (prepared.plan.plan_sha256, prepared.phrase)
        if prepared.empty:  # the link exists: done with no write, no pair and no question
            recorded = _record(s, n, "done", full=True)
            if not recorded:
                return Ended("done", recorded=False, n=n)
            continue
        ended = _write_loop(s, n, len(links), link, prepared, full=True)
        if ended.step != "done" or not ended.recorded:
            return ended
    return Ended("done")


def after_create(s: Session, shown: Sequence[Other | None], *, before: str) -> Ended:
    """The link step of a full create (and of ``accept``): never raises for a failed link.

    ``ctx.link_ran`` is set before the first dry-run and ``ctx.link_step`` on every exit path
    (an unexpected error included), so ``post-create`` always sees what happened.
    """
    call = s.call
    call.link_ran = True
    call.link_step = "failed"  # until the step ends done
    row = drafts.get_draft(s.conn, s.draft_id)
    if row is None:
        return Ended("failed", CliError("draft_not_found", "the draft is gone"))
    try:
        check_stored(row.links)
        ended = _step(s, row.links, shown)
    except CliError as exc:
        _refresh_counts(s)
        return Ended("failed", exc, stage="link_dry_run", n=None)
    _refresh_counts(s)
    if ended.step == "done" and ended.recorded:
        row = drafts.get_draft(s.conn, s.draft_id)
        if row is not None and all(link.step == "done" for link in row.links):
            call.link_step = "done"
    _log_end(s, before, call.link_step == "done")
    return ended


# --- the link-only run -----------------------------------------------------------------------


def check_flags(args: Any, row: Draft) -> None:
    """A link-only run takes ``--link``, ``--sprint``, ``--board``, ``--site``, ``--project`` (the
    stored value), ``--dry-run`` and the global flags; any other flag is exit 2
    ``invalid_combination``."""
    other = (args.type, args.parent, args.assign, args.ticket_label, args.set_fields)
    if any(v is not None for v in other) or args.again:
        raise usage_error("invalid_combination", "a link-only run takes --link only")
    if (args.project is not None and args.project != row.project) or (
        args.site is not None and args.site != row.site
    ):
        raise usage_error(
            "invalid_combination", "a link-only run cannot change the site or the project"
        )


@dataclass(frozen=True)
class Screened:
    """One link of a link-only run after the dry-run: its plan, or ``None`` when it is unchanged."""

    n: int
    link: Link
    other: Other
    plan: tc.LinkPlan | None


def combined_hash(plans: Sequence[tc.LinkPlan]) -> str:
    """The sha256 of the links' ``plan_sha256`` values in link order, each followed by a newline."""
    text = "".join(p.plan.plan_sha256 + "\n" for p in plans)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _result_doc(
    row: Draft, key: str, url: str, *, dry_run: bool, warnings: Sequence[str] = ()
) -> dict[str, Any]:
    shown = drafts.draft_json(row)
    return {
        "draft": {
            **{k: shown[k] for k in ("draft_id", "status", "origin", "site", "project", "type")},
            "created_key": row.created_key,
            "created_url": row.created_url,
            "attempts": shown["attempts"],
        },
        "ticket": {"key": key, "url": url, "reused": False},
        "sprint_step": row.sprint.step,
        "link_step": aggregate(row.links),
        "links": shown["links"],
        "sprint": None
        if row.sprint.selector is None
        else {
            "selector": row.sprint.selector,
            "id": row.sprint.id,
            "name": row.sprint.name,
            "board": row.sprint.board,
            "step": row.sprint.step,
        },
        "attempt": None,
        "dry_run": dry_run,
        "plan": None,
        "warnings": [{"code": c} for c in warnings][:100],
    }


def _screen_items(url: str, screened: Sequence[Screened], warnings: Sequence[str]) -> list[Item]:
    items = [Item("url", url)]
    for s in screened:
        rows = [
            link_item_text(s.link.type, s.link.direction, s.link.other, None, first=False),
        ]
        phrase = s.plan.phrase if s.plan is not None else None
        if phrase:
            rows.append(phrase)
        rows.append(s.other.line)
        if s.n == screened[0].n:
            rows.append(
                "outward: the new ticket is the source; inward: the new ticket is the target"
            )
        items.append(Item(f"link {s.n}", "\n".join(rows)))
    if warnings:
        items.append(Item("warnings", "\n".join(warnings)))
    return items


def _facts_text(
    key: str, row: Draft, screened: Sequence[Screened], sha: str | None, warns: list[str]
) -> str:
    lines = [
        "state: links_only",
        f"site: {row.site}",
        f"project: {row.project}",
        f"ticket: {key}",
        f"links: {sum(1 for x in screened if x.plan is not None)}",
        f"plan: {sha or 'none'}",
    ]
    for x in screened:
        phrase = x.plan.phrase if x.plan is not None else None
        lines.append(
            "link: " + " ".join(sanitize(phrase or f"{x.link.type} {x.link.other}").split())
        )
    lines += [f"warning: {' '.join(sanitize(w).split())}" for w in warns]
    return "\n".join(lines) + "\n"


def only(
    s: Session,
    row: Draft,
    *,
    given: Sequence[Link] | None,
    dry_run: bool,
    declined: Callable[[dict[str, Any]], CliError],
) -> Outcome:
    """The link-only run on a ``created``, ``sprint_failed`` or ``links_failed`` draft (T23).

    ``given`` are the call's ``--link`` values (``None``: not given). The version check, the reads
    of the other tickets and the dry-run of every link come first: an error there changes nothing
    and runs no hook (exit 12). The screen shows the plans; only ``y`` or ``yes`` on a screen that
    showed everything writes. After the yes every other ticket is read again (any mismatch or
    failure is exit 12 ``lower_failed`` before the write, nothing saved), T23 saves the call's
    ``--link`` edit once, and each link runs the write with the hash its screen showed.
    """
    assert row.created_key is not None and row.created_url is not None
    call = s.call
    call.ticket_key = row.created_key
    links = row.links if given is None else merge(row.links, given)
    edited = tuple(links) != tuple(row.links)
    # What post-create reports when the run ends before the yes: the links it was to write.
    call.links_total, call.links_done = counts(links)
    todo = [(n, link) for n, link in enumerate(links, 1) if link.step != "done"]
    if not todo:  # nothing to write: a drop-only edit is local, so it needs no question and no hook
        if edited and not dry_run:
            _save_edit(s, links)
        latest = drafts.get_draft(s.conn, s.draft_id) if not dry_run else row
        assert latest is not None
        doc = _result_doc(latest, row.created_key, row.created_url, dry_run=dry_run)
        return Outcome(result=doc, text="no link is left to add\n")
    others = read_others(s.client, [link for _, link in todo], site=row.site)
    if any(o is None for o in others):
        raise not_found_blocked().as_error()
    screened = [_plan_one(s, n, link, other) for (n, link), other in zip(todo, others, strict=True)]
    writes = [x for x in screened if x.plan is not None]
    warns = [w for x in screened if x.plan is not None for w in x.plan.plan.warnings]
    if cross := cross_project(links, row.project):
        warns += ["link_cross_project"] * len(cross)
    sha = combined_hash([x.plan for x in writes if x.plan is not None]) if writes else None
    if dry_run:
        doc = _result_doc(
            replace(row, links=tuple(links)) if edited else row,
            row.created_key,
            row.created_url,
            dry_run=True,
            warnings=warns,
        )
        return Outcome(result=doc, text=_facts_text(row.created_key, row, screened, sha, warns))
    if not writes:  # every plan is unchanged: no prompt, no attempted record, post-create runs
        if edited:
            _save_edit(s, links)
        for x in screened:
            if not _record(s, x.n, "done", full=False):
                raise _not_recorded(s, row)
        call.link_ran = True  # only once the edit and every record are saved
        call.link_step = "done"
        return _finished(s, row, Ended("done"), warns)
    items = _screen_items(row.created_url, screened, warns)
    facts = _facts(s, 0, len(writes), sha)
    prompt = f"Add {len(writes)} link(s) to {row.created_key}? [y/N]"
    if not sprint.ask(s, items, facts, prompt):
        raise declined(
            _result_doc(row, row.created_key, row.created_url, dry_run=False, warnings=warns)
        )
    # The re-read of every other ticket right after the yes: nothing is saved or written when
    # one differs from the screen or cannot be read.
    now = read_others(s.client, [x.link for x in screened], site=row.site)
    if any(a is None or a != x.other for a, x in zip(now, screened, strict=True)):
        raise CliError(
            "lower_failed",
            "an other ticket changed since the screen; nothing was saved or written",
            details={"tool": "ticketctl"},
        )
    call.link_ran = True
    call.link_step = "failed"
    edit_saved = not edited
    before = row.status

    def save_edit() -> CliError | None:
        nonlocal edit_saved
        if edit_saved:
            return None
        try:
            _save_edit(s, links)
        except CliError as exc:
            return exc
        edit_saved = True
        return None

    ended = Ended("done")
    for x in screened:
        if x.plan is None:
            err = save_edit()
            if err is not None:
                raise err
            if not _record(s, x.n, "done", full=False):
                ended = Ended("done", recorded=False, n=x.n)
                break
            continue
        if call.pending_signal is not None:
            ended = Ended("failed", _signal_partial(s, None if edit_saved else links), n=x.n)
            break
        ended = _write_loop(
            s,
            x.n,
            len(writes),
            x.link,
            x.plan,
            full=False,
            before_write=save_edit,
            edit_saved=lambda: edit_saved,
        )
        if ended.step != "done" or not ended.recorded:
            break
    _refresh_counts(s)
    latest = drafts.get_draft(s.conn, s.draft_id)
    if (
        ended.step == "done"
        and ended.recorded
        and latest is not None
        and all(link.step == "done" for link in latest.links)
    ):
        call.link_step = "done"
    _log_end(s, before, call.link_step == "done")
    return _finished(s, row, ended, warns)


def _plan_one(s: Session, n: int, link: Link, other: Other | None) -> Screened:
    assert other is not None
    got = _prepare(s, n, link, None, reread=False)
    if isinstance(got, CliError):
        raise got
    return Screened(n, link, other, None if got.empty else got)


def _save_edit(s: Session, links: Sequence[Link]) -> None:
    """T23: the call's ``--link`` edit, once. A refused transaction is exit 12 ``unavailable``."""
    try:
        transitions.apply(
            s.conn,
            s.draft_id,
            "T23",
            check_lease=s.check_lease,
            links=tuple(link for link in links),
        )
    except StateError as exc:
        raise CliError(
            exc.code, exc.message, reason=getattr(exc, "reason", None), draft_id=s.draft_id
        ) from None
    except _RECORD_ERRORS:
        raise CliError("unavailable", "the draft could not be updated", reason="locked") from None


def _not_recorded(s: Session, row: Draft) -> CliError:
    return CliError(
        "unavailable",
        f"the links of {sanitize(s.key)} were added but the draft could not be updated",
        details={"key": s.key},
        draft_id=s.draft_id,
    )


def _finished(s: Session, row: Draft, ended: Ended, warnings: Sequence[str]) -> Outcome:
    latest = drafts.get_draft(s.conn, s.draft_id)
    assert latest is not None
    doc = _result_doc(latest, s.key, s.url, dry_run=False, warnings=warnings)
    if ended.step == "failed":
        err = ended.error or CliError("internal", "the link step failed")
        err.draft_id = s.draft_id
        err.result = doc
        raise err
    if not ended.recorded:
        raise CliError(
            "unavailable",
            f"a link of {sanitize(s.key)} was added but the draft could not be updated",
            details={"key": s.key},
            draft_id=s.draft_id,
            result=doc,
        )
    lines = [sanitize(s.key), sanitize(s.url), "links: done"]
    return Outcome(result=doc, text="\n".join(lines) + "\n")


__all__ = [
    "Ended",
    "Other",
    "Session",
    "after_create",
    "aggregate",
    "check_plan",
    "counts",
    "merge",
    "only",
    "read_others",
]
