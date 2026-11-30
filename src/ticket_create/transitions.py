"""The draft state machine: transitions T1 to T19 as data, applied by one function.

``TABLE`` is the interface's Transitions table (docs/interface.md) as data: for each row
the statuses it may start from, the outcomes it may end in and the rule for attempts and
generation. ``apply`` is the only way a status changes. In one ``BEGIN IMMEDIATE``
transaction it re-reads the row, checks the row's status against the table, runs the
transition's effects through the ``drafts`` API (every write is conditional on the status
and generation just read) and commits, or rolls everything back. A failed guard, an
undefined (status, transition) pair or an invalid value therefore changes nothing.

Rules:

* A transition name or status the table does not define raises ``UndefinedTransition``
  (an internal error, exit 1) before anything is written.
* Values travel as parameters through ``drafts``; stored artifact text is written as
  given and never altered, trimmed or interpreted.
* Attempts are appended only by T10 and overwritten (``unknown`` to a definite outcome)
  only by T11, T12, T13 and T15. Generation moves only under ``--again`` (T10, T15).
* The seed is never written here; T5 reads it, so a continuation rebuilds its header
  from ``seed`` and not from the last artifact.
* Origin is sticky: only ``interactive`` to ``headless``, at T3 or T5, never back.
* Whether a draft is live, whether a lease is held and whether the agent teardown
  worked are decided by the caller (the gate and the lease, issues #11 and #12) and
  arrive as inputs (``live``, ``locked``, ``teardown_failed``) or through the lease seam.

The lease seam: ``apply`` takes ``check_lease``, a callable run inside the write
transaction before the row is read. The lease implementation passes a function that
raises when the connection's holder no longer owns the draft's lease token, so every
transition is conditional on the lease token and a foreign token changes nothing.
TODO(#12): the gate and the commands pass the lease check here (``with lease.transaction``)
once ``lease.py`` is merged; this module does not depend on it.

The ``ticketctl_attempt_id`` of an attempt can only be stored while the attempt is
overwritten (T11 to T13) or when it is inserted (T10), because the database refuses to
change it on an attempt that stays ``unknown``. T14 therefore stores nothing: the id of
an unresolved attempt lives only in the audit record.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final

from . import drafts
from .drafts import (
    ArtifactRef,
    Attempt,
    Draft,
    DraftWarning,
    Failure,
    Seed,
    Sprint,
)
from .state import StateError

# --- errors and results -----------------------------------------------------------------


class TransitionError(StateError):
    """A refused or impossible transition. ``code`` and ``exit_code`` follow the exit table."""


class UndefinedTransition(TransitionError):
    """The transition (or its status) is not in the table: an internal error, exit 1."""

    def __init__(self, message: str) -> None:
        super().__init__("internal", 1, message)


class NoSuchDraft(TransitionError):
    def __init__(self) -> None:
        super().__init__("draft_not_found", 10, "no such draft")


class Refused(TransitionError):
    """A guard the interface names (exit 20 ``live``, ``attempt_recorded``, ...)."""


class LostRace(TransitionError):
    """The row is not what the caller was granted (a changed run token): exit 12."""

    def __init__(self, message: str) -> None:
        super().__init__("unavailable", 12, message)


@dataclass(frozen=True)
class ArtifactContent:
    """A validated artifact, as the transitions store it (``slot.Slots`` plus its file).

    ``labels`` is ``None`` when the artifact omitted the key. ``sha256`` and ``size`` are
    those of the frozen file.
    """

    type: str
    title: str
    body_md: str
    sha256: str
    size: int
    parent: str | None = None
    labels: tuple[str, ...] | None = None
    assignee: str | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)
    notes: str | None = None


@dataclass(frozen=True)
class Applied:
    """What ``apply`` did. ``draft`` is the row afterwards, ``None`` when it was deleted."""

    transition: str
    before: str | None
    draft: Draft | None
    changed: bool
    refusal: str | None = None  # T8's exit 20 reason; T18 and T19 ``teardown_failed``
    attempt: Attempt | None = None  # the row T10 appended
    resolved: int = 0  # attempts T15 overwrote


# --- the table --------------------------------------------------------------------------

_ALL: Final = frozenset(drafts.STATUSES)
_CONTINUE: Final = frozenset({"drafting", "failed", "abandoned", "ready"})
_SPRINT_DONE_STEPS: Final = frozenset({"failed", "pending"})
_EDIT_OVERRIDES: Final = {
    "title": "title",
    "body_md": "body",
    "type": "type",
    "project": "project",
    "site": "site",
    "parent": "parent",
    "assignee": "assignee",
    "ticket_labels": "labels",
    "fields": "fields",
    "sprint": "sprint",
}
_FROZEN_BY_ATTEMPT: Final = frozenset({"site", "project"})


@dataclass(frozen=True)
class _Ctx:
    conn: sqlite3.Connection
    draft_id: str
    row: Draft | None
    tid: str


@dataclass(frozen=True)
class Spec:
    """One row of the interface table.

    ``sources`` are the statuses the row may be in (T1: none, the row does not exist yet;
    T2: the ``drafting`` row T1 just wrote). ``targets`` are the statuses the transition
    may end in, plus ``unchanged``, ``rest_status`` and ``deleted``. ``attempts`` and
    ``generation`` state the rule for those two things.
    """

    id: str
    sources: frozenset[str]
    targets: frozenset[str]
    attempts: str  # none | insert | resolve_one | resolve_all | delete
    generation: str  # same | plus_one_under_again
    run: Callable[..., Applied]


def _done(ctx: _Ctx, *, changed: bool = True, **extra: Any) -> Applied:
    row = drafts.get_draft(ctx.conn, ctx.draft_id)
    return Applied(ctx.tid, _before(ctx), row, changed, **extra)


def _before(ctx: _Ctx) -> str | None:
    return None if ctx.row is None else ctx.row.status


def _write(ctx: _Ctx, changes: Mapping[str, object]) -> None:
    """Conditional update: the row must still have the status and generation just read."""
    row = ctx.row
    assert row is not None
    expect = {"status": row.status, "generation": row.generation}
    if not drafts.update_draft(ctx.conn, ctx.draft_id, changes, expect=expect):
        raise LostRace("the draft changed while the transition ran")


def _current(ctx: _Ctx) -> Draft:
    got = drafts.get_draft(ctx.conn, ctx.draft_id)
    if got is None:  # pragma: no cover - the row was just written inside this transaction
        raise NoSuchDraft()
    return got


def _settle_status(ctx: _Ctx) -> None:
    """Set the status to ``rest_status`` of the row as it now stands."""
    now = _current(ctx)
    ok = drafts.update_draft(
        ctx.conn,
        ctx.draft_id,
        {"status": drafts.rest_status(now)},
        expect={"generation": now.generation},
    )
    if not ok:  # pragma: no cover - same transaction
        raise LostRace("the draft changed while the transition ran")


def _row(ctx: _Ctx) -> Draft:
    assert ctx.row is not None
    return ctx.row


def _requested(sprint: Sprint) -> bool:
    """A sprint was requested and its step has not started."""
    return sprint.selector is not None and sprint.step == "none"


def _unresolved(row: Draft, n: object) -> Attempt:
    """The ``unknown`` attempt ``n`` of the current generation, else an undefined transition."""
    if type(n) is not int:
        raise ValueError("attempt_n is an integer")
    for attempt in row.attempts:
        if attempt.n == n:
            if attempt.outcome == "unknown" and attempt.generation == row.generation:
                return attempt
            break
    raise UndefinedTransition("no unresolved attempt of the current generation")


def _again_changes(row: Draft, sprint_selector: str | None) -> dict[str, object]:
    """``--again``: a new generation, the old ticket forgotten, the sprint reset (T10, T15)."""
    return {
        "generation": row.generation + 1,
        "created_key": None,
        "created_url": None,
        "sprint": Sprint(selector=sprint_selector),
    }


def _check_again(row: Draft, again: bool, sprint_selector: str | None) -> None:
    if sprint_selector is not None and not again:
        raise ValueError("a sprint selector is given with --again only (T9 saves a plain one)")
    if again and row.status == "ready":
        raise Refused("invalid_combination", 2, "--again needs a draft that was written")


# --- T1, T2 -----------------------------------------------------------------------------


def _t1(
    ctx: _Ctx,
    *,
    origin: str,
    site: str,
    project: str,
    run_token: str | None,
    repo: str | None = None,
    type: str | None = None,
    seed: Seed | None = None,
) -> Applied:
    drafts.insert_draft(
        ctx.conn,
        draft_id=ctx.draft_id,
        origin=origin,
        site=site,
        project=project,
        run_token=run_token,
        repo=repo,
        type=type,
        seed=seed,
    )
    return _done(ctx)


def _t2(ctx: _Ctx, *, run_token: str, agent_id: str | None = None) -> Applied:
    row = _row(ctx)
    if row.artifact is not None or row.attempts or row.failure is not None:
        raise UndefinedTransition("T2 is defined for the row of a new draft only")
    if row.run_token != run_token:
        raise LostRace("the draft belongs to another run")
    if agent_id is None:
        drafts.delete_draft(ctx.conn, ctx.draft_id)
        return Applied(ctx.tid, row.status, None, True)
    # The launch made an agent record whose teardown failed: keep the row so that
    # `discard` and `prune` retry the teardown.
    _write(
        ctx, {"status": "failed", "failure": Failure("launch_failed", None), "agent_id": agent_id}
    )
    return _done(ctx)


# --- T3, T4, T7, T8 ---------------------------------------------------------------------


def _t3(ctx: _Ctx, *, run_token: str, headless: bool = False) -> Applied:
    row = _row(ctx)
    if run_token == row.run_token:
        raise ValueError("a continuation needs a new run token")
    changes: dict[str, object] = {"run_token": run_token}
    if row.status != "ready":  # a stored artifact keeps its status; the others resume
        changes["status"] = "drafting"
    if headless and row.origin != "headless":  # sticky: interactive never replaces headless
        changes["origin"] = "headless"
    _write(ctx, changes)
    return _done(ctx)


def _nothing(ctx: _Ctx) -> Applied:
    """T4 and T7: nothing is written."""
    row = _row(ctx)
    return Applied(ctx.tid, row.status, row, False)


def _t8(ctx: _Ctx) -> Applied:
    row = _row(ctx)
    reason = "draft_not_ready" if row.status == "unknown" else "already_created"
    return Applied(ctx.tid, row.status, row, False, refusal=reason)


# --- T5, T6 -----------------------------------------------------------------------------


def _merge_labels(fixed: tuple[str, ...], given: tuple[str, ...]) -> tuple[str, ...]:
    """The fixed list first, then the artifact's other labels, capped (the fixed ones stay)."""
    out = list(fixed)
    for label in given:
        if label not in out and len(out) < drafts.LABELS_MAX:
            out.append(label)
    return tuple(out)


def _warnings(seed: Seed, art: ArtifactContent) -> tuple[DraftWarning, ...]:
    out: list[DraftWarning] = []
    if seed.type is not None and art.type != seed.type:
        out.append(DraftWarning("fixed_field_changed", "type", art.type))
    if seed.parent is not None and art.parent != seed.parent:
        out.append(DraftWarning("fixed_field_changed", "parent", art.parent))
    fixed = seed.ticket_labels or ()
    if fixed and not set(fixed) <= set(art.labels or ()):
        value = None if art.labels is None else ", ".join(art.labels)
        out.append(DraftWarning("fixed_field_changed", "ticket_labels", value))
    return tuple(out)


def _t5(
    ctx: _Ctx,
    *,
    content: ArtifactContent,
    run_headless: bool = False,
    run_token: str | None = None,
) -> Applied:
    row = _row(ctx)
    if not isinstance(content, ArtifactContent):
        raise ValueError("T5 takes the validated artifact content")
    if run_token is not None and run_token != row.run_token:
        raise LostRace("the draft belongs to another run")
    seed = row.seed
    fixed_labels = seed.ticket_labels or ()
    changes: dict[str, object] = {
        "status": "ready",
        "type": seed.type if seed.type is not None else content.type,
        "title": content.title,
        "body_md": content.body_md,
        "parent": seed.parent if seed.parent is not None else content.parent,
        "assignee": content.assignee,
        "ticket_labels": list(_merge_labels(fixed_labels, content.labels or ())),
        "fields": dict(content.fields),
        "notes": content.notes,
        "overrides": [],
        "warnings": list(_warnings(seed, content)),
        "failure": None,
        "artifact": ArtifactRef(content.sha256, content.size),
    }
    if run_headless and row.origin != "headless":
        changes["origin"] = "headless"
    _write(ctx, changes)
    return _done(ctx)


def _t6(
    ctx: _Ctx,
    *,
    failure: Failure | None = None,
    abandoned: bool = False,
    agent_id: str | None = None,
) -> Applied:
    row = _row(ctx)
    changes: dict[str, object]
    if row.artifact is not None:
        if failure is None:
            raise ValueError("a run that failed after an artifact was stored names its failure")
        changes = {"status": "ready", "failure": failure}
    elif abandoned:
        if failure is not None:
            raise ValueError("an abandoned draft has no failure")
        changes = {"status": "abandoned", "failure": None}
    else:
        if failure is None:
            raise ValueError("a failed draft names its failure")
        changes = {"status": "failed", "failure": failure}
    if agent_id is not None:
        changes["agent_id"] = agent_id
    _write(ctx, changes)
    return _done(ctx)


# --- T9 ---------------------------------------------------------------------------------


def _t9(ctx: _Ctx, *, edits: Mapping[str, object]) -> Applied:
    row = _row(ctx)
    if not isinstance(edits, Mapping):
        raise ValueError("edits is a mapping of column to value")
    for column in edits:
        if type(column) is not str or column not in _EDIT_OVERRIDES:
            raise ValueError(f"{column!r} is not an editable field")
    if not edits:
        return Applied(ctx.tid, row.status, row, False)
    frozen = any(
        a.generation == row.generation and a.outcome in ("unknown", "created", "reused")
        for a in row.attempts
    )
    for column in _FROZEN_BY_ATTEMPT & edits.keys():
        if frozen and edits[column] != (row.site if column == "site" else row.project):
            raise Refused("attempt_recorded", 20, f"{column} is frozen once an attempt is recorded")
    names = list(row.overrides)
    for column in edits:
        if _EDIT_OVERRIDES[column] not in names:
            names.append(_EDIT_OVERRIDES[column])
    _write(ctx, {**edits, "overrides": names})
    return _done(ctx)


# --- T10 to T15 -------------------------------------------------------------------------


def _t10(
    ctx: _Ctx,
    *,
    plan_sha256: str,
    again: bool = False,
    sprint_selector: str | None = None,
    attempt_id: str | None = None,
    ticketctl_attempt_id: str | None = None,
) -> Applied:
    row = _row(ctx)
    if row.body_md is None:
        raise UndefinedTransition("a draft with no body cannot be created")
    _check_again(row, again, sprint_selector)
    if row.status in ("created", "sprint_failed") and not again:
        raise Refused("already_created", 20, "a ticket exists; create --again makes another")
    changes: dict[str, object] = {"status": "unknown"}
    if again:
        changes.update(_again_changes(row, sprint_selector))
    # The row first: insert_attempt reads generation, site and project from it.
    _write(ctx, changes)
    attempt = drafts.insert_attempt(
        ctx.conn,
        ctx.draft_id,
        plan_sha256=plan_sha256,
        body_sha256=hashlib.sha256(row.body_md.encode("utf-8")).hexdigest(),
        attempt_id=attempt_id,
        ticketctl_attempt_id=ticketctl_attempt_id,
    )
    return _done(ctx, attempt=attempt)


def _t11(
    ctx: _Ctx,
    *,
    attempt_n: int,
    outcome: str,
    ticket_key: str,
    ticket_url: str | None = None,
    ticketctl_attempt_id: str | None = None,
) -> Applied:
    row = _row(ctx)
    _unresolved(row, attempt_n)
    if outcome not in ("created", "reused"):
        raise ValueError("ticketctl exit 0 gives created or reused")
    drafts.resolve_attempt(
        ctx.conn,
        ctx.draft_id,
        attempt_n,
        outcome,
        ticket_key=ticket_key,
        ticketctl_attempt_id=ticketctl_attempt_id,
    )
    sprint = row.sprint
    if _requested(sprint):
        sprint = replace(sprint, step="pending")
    _write(
        ctx,
        {
            "created_key": ticket_key,
            "created_url": ticket_url,
            "sprint": sprint,
            "status": "sprint_failed" if sprint.step in _SPRINT_DONE_STEPS else "created",
        },
    )
    return _done(ctx)


def _fail_attempt(ctx: _Ctx, *, attempt_n: int, ticketctl_attempt_id: str | None = None) -> Applied:
    """T12 and T13: a definite refusal; the status falls back to ``rest_status``."""
    _unresolved(_row(ctx), attempt_n)
    drafts.resolve_attempt(
        ctx.conn,
        ctx.draft_id,
        attempt_n,
        "failed",
        ticketctl_attempt_id=ticketctl_attempt_id,
    )
    _settle_status(ctx)
    return _done(ctx)


def _t14(ctx: _Ctx, *, attempt_n: int) -> Applied:
    row = _row(ctx)
    _unresolved(row, attempt_n)
    return Applied(ctx.tid, row.status, row, False)


def _t15(
    ctx: _Ctx,
    *,
    ticket_key: str,
    ticket_url: str | None = None,
    again: bool = False,
    sprint_selector: str | None = None,
) -> Applied:
    row = _row(ctx)
    _check_again(row, again, sprint_selector)
    generation = row.generation
    sprint = row.sprint
    changes: dict[str, object] = {}
    if again:
        changes = _again_changes(row, sprint_selector)
        generation = row.generation + 1
        sprint = Sprint(selector=sprint_selector)
    if _requested(sprint):
        sprint = replace(sprint, step="pending")
    changes.update({"created_key": ticket_key, "created_url": ticket_url, "sprint": sprint})
    _write(ctx, changes)
    resolved = drafts.resolve_unknown_attempts(ctx.conn, ctx.draft_id, generation, ticket_key)
    _settle_status(ctx)
    return _done(ctx, resolved=resolved)


# --- T16, T17 ---------------------------------------------------------------------------


def _sprint_step(
    ctx: _Ctx, step: str, sprint_id: str | None, sprint_name: str | None, board: str | None
) -> Applied:
    row = _row(ctx)
    if row.created_key is None:
        raise UndefinedTransition("a sprint step needs a created ticket")
    sprint = replace(
        row.sprint,
        step=step,
        id=sprint_id if sprint_id is not None else row.sprint.id,
        name=sprint_name if sprint_name is not None else row.sprint.name,
        board=board if board is not None else row.sprint.board,
    )
    _write(
        ctx,
        {"sprint": sprint, "status": "sprint_failed" if step in _SPRINT_DONE_STEPS else "created"},
    )
    return _done(ctx)


def _t16(
    ctx: _Ctx,
    *,
    step: str = "failed",
    sprint_id: str | None = None,
    sprint_name: str | None = None,
    board: str | None = None,
) -> Applied:
    if step not in _SPRINT_DONE_STEPS:
        raise ValueError("a sprint step that fails or does not finish is failed or pending")
    return _sprint_step(ctx, step, sprint_id, sprint_name, board)


def _t17(
    ctx: _Ctx,
    *,
    succeeded: bool,
    sprint_id: str | None = None,
    sprint_name: str | None = None,
    board: str | None = None,
) -> Applied:
    if type(succeeded) is not bool:
        raise ValueError("succeeded is true or false")
    return _sprint_step(ctx, "done" if succeeded else "failed", sprint_id, sprint_name, board)


# --- T18, T19 ---------------------------------------------------------------------------


def _delete(ctx: _Ctx, teardown_failed: bool) -> Applied:
    row = _row(ctx)
    if teardown_failed:  # the row stays so that a later discard or prune retries
        return Applied(ctx.tid, row.status, row, False, refusal="teardown_failed")
    drafts.delete_draft(ctx.conn, ctx.draft_id)
    return Applied(ctx.tid, row.status, None, True)


def _t18(ctx: _Ctx, *, live: bool, teardown_failed: bool = False) -> Applied:
    if live:
        raise Refused("live", 20, "the draft is live")
    return _delete(ctx, teardown_failed)


def _t19(
    ctx: _Ctx, *, live: bool, locked: bool, cutoff: str, teardown_failed: bool = False
) -> Applied:
    row = _row(ctx)
    if locked:
        raise Refused("locked", 12, "the draft's lease is held")
    if live:
        raise Refused("live", 20, "the draft is live")
    if not isinstance(cutoff, str) or not row.updated_at < cutoff:
        raise Refused("retained", 20, "the draft is within its retention")
    return _delete(ctx, teardown_failed)


def _spec(
    tid: str,
    sources: set[str] | frozenset[str],
    targets: set[str],
    attempts: str,
    generation: str,
    run: Callable[..., Applied],
) -> Spec:
    return Spec(tid, frozenset(sources), frozenset(targets), attempts, generation, run)


_SAME = "same"
_AGAIN = "plus_one_under_again"

TABLE: Final[dict[str, Spec]] = {
    s.id: s
    for s in (
        _spec("T1", set(), {"drafting"}, "none", _SAME, _t1),
        _spec("T2", {"drafting"}, {"deleted", "failed"}, "none", _SAME, _t2),
        _spec("T3", _CONTINUE, {"drafting", "ready"}, "none", _SAME, _t3),
        _spec("T4", _CONTINUE, {"unchanged"}, "none", _SAME, _nothing),
        _spec("T5", {"drafting", "ready"}, {"ready"}, "none", _SAME, _t5),
        _spec("T6", {"drafting", "ready"}, {"ready", "failed", "abandoned"}, "none", _SAME, _t6),
        _spec("T7", {"drafting", "ready"}, {"unchanged"}, "none", _SAME, _nothing),
        _spec("T8", {"created", "sprint_failed", "unknown"}, {"unchanged"}, "none", _SAME, _t8),
        _spec(
            "T9",
            {"ready", "unknown", "created", "sprint_failed"},
            {"unchanged"},
            "none",
            _SAME,
            _t9,
        ),
        _spec(
            "T10",
            {"ready", "unknown", "created", "sprint_failed"},
            {"unknown"},
            "insert",
            _AGAIN,
            _t10,
        ),
        _spec("T11", {"unknown"}, {"created", "sprint_failed"}, "resolve_one", _SAME, _t11),
        _spec("T12", {"unknown"}, {"rest_status"}, "resolve_one", _SAME, _fail_attempt),
        _spec("T13", {"unknown"}, {"rest_status"}, "resolve_one", _SAME, _fail_attempt),
        _spec("T14", {"unknown"}, {"unknown"}, "none", _SAME, _t14),
        _spec("T15", {"ready", "unknown"}, {"rest_status"}, "resolve_all", _AGAIN, _t15),
        _spec("T16", {"created", "sprint_failed"}, {"sprint_failed"}, "none", _SAME, _t16),
        _spec(
            "T17", {"created", "sprint_failed"}, {"created", "sprint_failed"}, "none", _SAME, _t17
        ),
        _spec("T18", _ALL, {"deleted"}, "delete", _SAME, _t18),
        _spec("T19", _ALL, {"deleted"}, "delete", _SAME, _t19),
    )
}


# --- apply ------------------------------------------------------------------------------


def apply(
    conn: sqlite3.Connection,
    draft_id: str,
    transition: str,
    *,
    check_lease: Callable[[sqlite3.Connection], None] | None = None,
    **inputs: Any,
) -> Applied:
    """Apply ``transition`` to the draft in one ``BEGIN IMMEDIATE`` transaction.

    Raises ``UndefinedTransition`` for a name or (status, transition) pair the table does
    not define, ``NoSuchDraft``, ``Refused`` for the interface's named refusals,
    ``LostRace`` when the row is not the one the caller was granted, and ``ValueError`` or
    ``TypeError`` for an invalid or undeclared input. Whatever is raised, nothing was
    written. ``check_lease`` is the lease seam (see the module docstring).
    """
    spec = TABLE.get(transition) if type(transition) is str else None
    if spec is None:
        raise UndefinedTransition("the transition is not defined")
    if conn.in_transaction:
        raise StateError("internal", 1, "a transition needs a connection with no open transaction")
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        raise StateError("unavailable", 12, "state.db is busy; retry later") from None
    try:
        if check_lease is not None:
            check_lease(conn)
        row = drafts.get_draft(conn, draft_id)
        if spec.id == "T1":
            if row is not None:
                raise UndefinedTransition("T1 is defined for a draft that does not exist yet")
        elif row is None:
            raise NoSuchDraft()
        elif row.status not in spec.sources:
            raise UndefinedTransition(f"{spec.id} is not defined for status {row.status}")
        result = spec.run(_Ctx(conn, draft_id, row, spec.id), **inputs)
        conn.execute("COMMIT")
        return result
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
