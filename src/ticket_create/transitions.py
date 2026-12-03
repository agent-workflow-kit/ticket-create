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
  given and never altered, trimmed or interpreted. Flags are real booleans, run tokens
  are 32 lowercase hex characters and the T19 cutoff is a ``utc_now`` timestamp; anything
  else is a ``ValueError`` (the caller-error channel) and changes nothing.
* Attempts are appended only by T10 and overwritten (``unknown`` to a definite outcome)
  only by T11, T12, T13 and T15. Generation moves only under ``--again`` (T10, T15).
* The seed is never written here; T5 reads it, so a continuation rebuilds its header
  from ``seed`` and not from the last artifact.
* Origin is sticky: only ``interactive`` to ``headless``, at T3 or T5, never back.
* Whether a draft is live, whether a lease is held and whether the agent teardown
  worked are decided by the caller (the gate and the lease, issues #11 and #12) and
  arrive as inputs (``live``, ``locked``, ``teardown_failed``) or through the lease seam.
  The caller computes them; this module only checks their type.
* Errors carry the project's codes (``errors.EXIT_CODES``) and, where the interface
  names one, a ``reason`` from ``errors.REASONS``.
* ``expect_status`` and ``expect_generation`` make a transition conditional on the row the
  caller observed; a row that moved on is a ``LostRace`` (exit 12), also when the
  transition is no longer defined for the status the row has now.

The lease seam: ``apply`` requires ``check_lease``, a callable run inside the write
transaction before the row is read. It has no default, so a caller can never skip the
lease by accident; ``NO_LEASE`` is the explicit no-op for T1, T2 and the tests.
The gate (``gate.enter``) returns the closure to pass (``Lease.check_token``, which raises
``LeaseLost`` when ``lease.token_matches(conn, draft_id, token)`` is false), so every
transition is conditional on the lease token and a foreign token changes nothing. ``create``'s
write runs ``Lease.check_fresh`` itself before T10 (``create.write_step``, issue #37). T2, T18
and T19 delete the draft's lease row with the draft. ``lease.transaction``
opens its own ``BEGIN IMMEDIATE`` and so does ``apply``: they cannot be nested, which is
why the lease reaches ``apply`` as this closure and not as a surrounding transaction.

The ``ticketctl_attempt_id`` of an attempt can only be stored while the attempt is
overwritten (T11 to T13) or when it is inserted (T10), because the database refuses to
change it on an attempt that stays ``unknown``. T14 therefore stores nothing: the id of
an unresolved attempt lives only in the audit record. An id already stored is never
replaced by another one.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, cast

from . import drafts
from .drafts import (
    ArtifactRef,
    Attempt,
    Draft,
    DraftWarning,
    Failure,
    Link,
    Seed,
    Sprint,
)
from .errors import EXIT_CODES, REASONS
from .state import StateError, _is_busy

# --- errors and results -----------------------------------------------------------------


class TransitionError(StateError):
    """A refused or impossible transition, with a project error code and a closed reason.

    ``code`` is a key of ``errors.EXIT_CODES`` and ``exit_code`` its value; ``reason`` is
    ``None`` or one of ``errors.REASONS[code]``. A wrong pair is a programming error.
    """

    def __init__(self, code: str, message: str, reason: str | None = None) -> None:
        if code not in EXIT_CODES:
            raise ValueError(f"unknown error code {code!r}")
        if reason is not None and reason not in REASONS.get(code, frozenset()):
            raise ValueError(f"reason {reason!r} is not allowed for code {code!r}")
        super().__init__(code, EXIT_CODES[code], message)
        self.reason = reason


class UndefinedTransition(TransitionError):
    """The transition (or its status) is not in the table: an internal error, exit 1."""

    def __init__(self, message: str) -> None:
        super().__init__("internal", message)


class NoSuchDraft(TransitionError):
    def __init__(self) -> None:
        super().__init__("draft_not_found", "no such draft")


class Refused(TransitionError):
    """A refusal the interface names: ``refused`` (exit 20) with its reason, ``usage`` with
    ``invalid_combination`` (exit 2) or ``unavailable`` with ``locked`` (exit 12)."""

    def __init__(self, code: str, reason: str, message: str) -> None:
        super().__init__(code, message, reason)


class LostRace(TransitionError):
    """The row is not what the caller was granted or observed: exit 12 ``unavailable``."""

    def __init__(self, message: str) -> None:
        super().__init__("unavailable", message, "locked")


def NO_LEASE(conn: sqlite3.Connection) -> None:
    """The explicit "no lease" for ``apply(check_lease=...)``; callers pass it on purpose."""


@dataclass(frozen=True)
class ArtifactContent:
    """A validated artifact, as the transitions store it (``slot.Slots`` plus its file).

    ``labels`` is ``None`` when the artifact omitted the key. ``sha256`` and ``size`` are
    those of the frozen file.

    ``outcomes.read_content`` builds this from the raw artifact JSON, not from ``slot.Slots``:
    ``Slots`` cannot signal "labels omitted" (``None`` against empty) and may hold ``Decimal``
    values (stored here as their canonical decimal text). ``apply`` checks the shape (T5) and
    never trusts it.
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
    links: tuple[Link, ...] = ()


@dataclass(frozen=True)
class Applied:
    """What ``apply`` did. ``draft`` is the row afterwards, ``None`` when it was deleted."""

    transition: str
    before: str | None
    draft: Draft | None
    changed: bool
    refusal: str | None = None  # a non-error outcome: T18 and T19 ``teardown_failed``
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
    "links": "links",
}
EDIT_OVERRIDES: Final = _EDIT_OVERRIDES
"""The draft column an edit of T9 changes and the name it adds to ``overrides``."""
_FROZEN_BY_ATTEMPT: Final = frozenset({"site", "project"})
_TOKEN_RE: Final = r"[0-9a-f]{32}"
_TS_RE: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"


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
    ``generation`` state the rule for those two things and ``outcomes`` the attempt
    outcomes the transition writes.
    """

    id: str
    sources: frozenset[str]
    targets: frozenset[str]
    attempts: str  # none | insert | resolve_one | resolve_all | delete
    generation: str  # same | plus_one_under_again
    run: Callable[..., Applied]
    outcomes: frozenset[str] = frozenset()
    resolves_others: bool = False  # also resolves the generation's other unknown attempts


# --- input checks -----------------------------------------------------------------------


def _flag(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} is true or false")
    return value


def _token(value: object, name: str = "run_token") -> str:
    if type(value) is not str or not re.fullmatch(_TOKEN_RE, value):
        raise ValueError(f"{name} is 32 lowercase hex characters")
    return value


def _cutoff(value: object) -> str:
    if type(value) is not str or not re.fullmatch(_TS_RE, value):
        raise ValueError("cutoff is a timestamp of the form YYYY-MM-DDTHH:MM:SS.ffffffZ")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        raise ValueError("cutoff is not a real timestamp") from None
    return value


def _opt_str(value: object, name: str) -> None:
    if value is not None and type(value) is not str:
        raise ValueError(f"{name} is text or null")


def _check_content(content: object) -> ArtifactContent:
    """The shape of the validated artifact; drafts checks the grammars when it stores them."""
    if not isinstance(content, ArtifactContent):
        raise ValueError("T5 takes the validated artifact content")
    for name, text in (
        ("type", content.type),
        ("title", content.title),
        ("body_md", content.body_md),
    ):
        if type(text) is not str:
            raise ValueError(f"{name} is text")
    if not content.title:
        raise ValueError("title is not empty")
    _opt_str(content.parent, "parent")
    _opt_str(content.assignee, "assignee")
    _opt_str(content.notes, "notes")
    labels = content.labels
    if labels is not None and (
        not isinstance(labels, tuple | list) or any(type(x) is not str for x in labels)
    ):
        raise ValueError("labels is a list of text or null")
    fields = content.fields
    if not isinstance(fields, Mapping) or any(type(k) is not str for k in fields):
        raise ValueError("fields is an object with text names")
    drafts._check_links(content.links)
    return content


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


def _keep_ticketctl_id(attempt: Attempt, given: str | None) -> None:
    """An id already stored is never replaced by another one."""
    if given is not None and attempt.ticketctl_attempt_id not in (None, given):
        raise ValueError("the attempt already has a different ticketctl_attempt_id")


def _resolve(ctx: _Ctx, n: int, outcome: str, **kw: Any) -> None:
    if not drafts.resolve_attempt(ctx.conn, ctx.draft_id, n, outcome, **kw):
        raise LostRace("the attempt was resolved while the transition ran")


def _again_links(row: Draft, links: object) -> tuple[Link, ...]:
    """``--again`` resets the links (T10, T15, T21, T25): every step ``none`` and the list
    replaced by the call's ``--link`` values when it gives any (``links`` not ``None``). A link
    that was ``done`` on the earlier ticket is never copied as done."""
    if links is not None and (
        not isinstance(links, tuple | list) or any(not isinstance(x, Link) for x in links)
    ):
        raise ValueError("links is a list of links or null")
    chosen = row.links if links is None else tuple(links)  # pyright: ignore[reportUnknownArgumentType]
    return tuple(replace(link, step="none") for link in chosen)


def _again_changes(
    row: Draft, sprint_selector: str | None, links: object = None
) -> dict[str, object]:
    """``--again``: a new generation, the old ticket forgotten, the sprint and links reset
    (T10, T15, T21, T25)."""
    changes: dict[str, object] = {
        "generation": row.generation + 1,
        "created_key": None,
        "created_url": None,
        "sprint": Sprint(selector=sprint_selector),
    }
    if row.links or links:
        changes["links"] = _again_links(row, links)
    return changes


def _check_again(row: Draft, again: bool, sprint_selector: str | None) -> None:
    _flag(again, "again")
    if sprint_selector is not None and not again:
        raise ValueError("a sprint selector is given with --again only (T9 saves a plain one)")
    if again and row.status == "ready":
        raise Refused("usage", "invalid_combination", "--again needs a draft that was written")


# --- T1, T2 -----------------------------------------------------------------------------


def _t1(
    ctx: _Ctx,
    *,
    origin: str,
    site: str,
    project: str,
    run_token: str,
    repo: str | None = None,
    type: str | None = None,
    seed: Seed | None = None,
) -> Applied:
    token = _token(run_token)
    if seed is not None and not isinstance(seed, Seed):
        raise ValueError("seed is a Seed")
    if seed is not None:  # a draft T5 could never fill is not created
        drafts._check_pattern(seed.type, drafts.TYPE_NAME_RE, "seed.type")
    drafts.insert_draft(
        ctx.conn,
        draft_id=ctx.draft_id,
        origin=origin,
        site=site,
        project=project,
        run_token=token,
        repo=repo,
        type=type,
        seed=seed,
    )
    return _done(ctx)


def _t2(ctx: _Ctx, *, run_token: str, agent_id: str | None = None) -> Applied:
    token = _token(run_token)
    row = _row(ctx)
    untouched = (
        row.artifact is None
        and not row.attempts
        and row.failure is None
        and row.agent_id is None
        and row.updated_at == row.created_at
    )
    if not untouched:
        raise UndefinedTransition("T2 is defined for the row T1 just wrote, untouched since")
    if row.run_token != token:
        raise LostRace("the draft belongs to another run")
    if agent_id is None:
        _delete_row(ctx)
        return Applied(ctx.tid, row.status, None, True)
    # The launch made an agent record whose teardown failed: keep the row so that
    # `discard` and `prune` retry the teardown.
    _write(
        ctx, {"status": "failed", "failure": Failure("launch_failed", None), "agent_id": agent_id}
    )
    return _done(ctx)


# --- T3, T4, T7, T8 ---------------------------------------------------------------------


def _t3(ctx: _Ctx, *, run_token: str, headless: bool = False, clear_agent: bool = False) -> Applied:
    token = _token(run_token)
    _flag(headless, "headless")
    _flag(clear_agent, "clear_agent")
    row = _row(ctx)
    if token == row.run_token:
        raise ValueError("a continuation needs a new run token")
    changes: dict[str, object] = {"run_token": token}
    if row.status != "ready":  # a stored artifact keeps its status; the others resume
        changes["status"] = "drafting"
    if headless and row.origin != "headless":  # sticky: interactive never replaces headless
        changes["origin"] = "headless"
    if clear_agent:  # the parked agent was torn down; a new session finds its own by label
        changes["agent_id"] = None
    _write(ctx, changes)
    return _done(ctx)


def _nothing(ctx: _Ctx) -> Applied:
    """T4 and T7: nothing is written."""
    row = _row(ctx)
    return Applied(ctx.tid, row.status, row, False)


def _t8(ctx: _Ctx) -> Applied:
    """T8, and T26 for ``links_failed`` (the same refusal)."""
    row = _row(ctx)
    reason = "draft_not_ready" if row.status == "unknown" else "already_created"
    raise Refused("refused", reason, "the draft cannot be continued")


# --- T5, T6 -----------------------------------------------------------------------------


def _merge_labels(fixed: tuple[str, ...], given: tuple[str, ...]) -> tuple[str, ...]:
    """The fixed labels first, then the artifact's others, each once, capped; surplus dropped."""
    out: list[str] = []
    for label in (*fixed, *given):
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
    run_token: str,
    run_headless: bool = False,
) -> Applied:
    token = _token(run_token)
    _flag(run_headless, "run_headless")
    art = _check_content(content)
    row = _row(ctx)
    if token != row.run_token:
        raise LostRace("the draft belongs to another run")
    seed = row.seed
    fixed_labels = seed.ticket_labels or ()
    changes: dict[str, object] = {
        "status": "ready",
        "type": seed.type if seed.type is not None else art.type,
        "title": art.title,
        "body_md": art.body_md,
        "parent": seed.parent if seed.parent is not None else art.parent,
        "assignee": art.assignee,
        "ticket_labels": list(_merge_labels(fixed_labels, tuple(art.labels or ()))),
        "fields": dict(art.fields),
        "notes": art.notes,
        "overrides": [],
        "links": tuple(replace(link, step="none") for link in art.links),
        "warnings": list(_warnings(seed, art)),
        "failure": None,
        "artifact": ArtifactRef(art.sha256, art.size),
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
    run_token: str | None = None,
) -> Applied:
    _flag(abandoned, "abandoned")
    token = None if run_token is None else _token(run_token)
    row = _row(ctx)
    if token is not None and token != row.run_token:
        raise LostRace("the draft belongs to another run")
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


def _check_sprint_edit(value: object) -> None:
    """T9 saves the selector (and a board) only; the resolved id, name and step are not its."""
    if (
        not isinstance(value, Sprint)
        or value.step != "none"
        or value.id is not None
        or value.name is not None
    ):
        raise ValueError("a sprint edit is a selector with step none and no id or name")


def attempt_recorded(row: Draft) -> bool:
    """A ticket could exist for the draft's current generation: ``site`` and ``project`` freeze."""
    return row.created_key is not None or any(
        a.generation == row.generation and a.outcome in ("unknown", "created", "reused")
        for a in row.attempts
    )


def _links_edit(row: Draft, edits: Mapping[str, object], again: bool) -> Mapping[str, object]:
    """T9 and T24 save the links a ``--link`` gave to a draft whose ticket does not exist yet.

    Under ``--again`` the stored links are left alone (T10 or T25 sets them, so a declined
    ``--again`` changes nothing); once a ticket exists a ``--link`` is a link-only run, which
    saves through T23 after its own yes, never through T9.
    """
    rest = {column: value for column, value in edits.items() if column != "links"}
    if again:
        return rest
    if row.created_key is not None:
        raise UndefinedTransition("a --link on a draft with a ticket is saved by T23 only")
    given = tuple(drafts._check_links(edits["links"]))
    if any(link.step != "none" for link in given):
        raise ValueError("a link edit holds links with step none")
    return {**rest, "links": given}


def _t9(ctx: _Ctx, *, edits: Mapping[str, object], again: bool = False) -> Applied:
    _flag(again, "again")
    row = _row(ctx)
    if not isinstance(edits, Mapping):
        raise ValueError("edits is a mapping of column to value")
    for column in edits:
        if type(column) is not str or column not in _EDIT_OVERRIDES:
            raise ValueError(f"{column!r} is not an editable field")
    if "sprint" in edits:
        _check_sprint_edit(edits["sprint"])
        if row.sprint.step != "none":
            if not again:
                # The stored sprint holds the resolved id, name and step that `rest_status` reads.
                raise Refused(
                    "refused", "attempt_recorded", "the sprint is frozen once its step has started"
                )
            # `--again`: T10 resets the sprint to the call's selector. Saving the edit now would
            # leave the old ticket with a sprint step `none` under the status `sprint_failed`
            # (and a declined `--again` must change nothing), so the stored sprint stays.
            edits = {column: value for column, value in edits.items() if column != "sprint"}
        else:
            edited = edits["sprint"]
            if isinstance(edited, Sprint) and edited.board is None and row.sprint.board is not None:
                edits = {**edits, "sprint": replace(edited, board=row.sprint.board)}
    if "links" in edits:
        edits = _links_edit(row, edits, again)
    if not edits:
        return Applied(ctx.tid, row.status, row, False)
    # `--again` lifts the freeze: the new generation gets its own site and project.
    frozen = not again and attempt_recorded(row)
    for column in _FROZEN_BY_ATTEMPT & edits.keys():
        if frozen and edits[column] != (row.site if column == "site" else row.project):
            raise Refused(
                "refused", "attempt_recorded", f"{column} is frozen once an attempt is recorded"
            )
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
    links: object = None,
) -> Applied:
    """T10, and T25 for ``links_failed`` (the links reset is the same under ``--again``)."""
    row = _row(ctx)
    _check_again(row, again, sprint_selector)
    if not row.body_md:
        raise UndefinedTransition("a draft with no body cannot be created")
    if row.status in ("created", "sprint_failed", "links_failed") and not again:
        raise Refused("refused", "already_created", "a ticket exists; create --again makes another")
    if links is not None and not again:
        raise ValueError("a links list is given with --again only (T9 saves a plain one)")
    changes: dict[str, object] = {"status": "unknown"}
    if again:
        changes.update(_again_changes(row, sprint_selector, links))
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
    if row.links:
        raise UndefinedTransition("a draft that holds links is moved by T20, not T11")
    return _landed(ctx, attempt_n, outcome, ticket_key, ticket_url, ticketctl_attempt_id)


def _t20(
    ctx: _Ctx,
    *,
    attempt_n: int,
    outcome: str,
    ticket_key: str,
    ticket_url: str | None = None,
    ticketctl_attempt_id: str | None = None,
) -> Applied:
    """T11 for a draft that holds links: every link step is set ``pending`` in the same
    transaction and the status is ``rest_status`` (``sprint_failed`` while a requested sprint
    step is not done, else ``links_failed``)."""
    if not _row(ctx).links:
        raise UndefinedTransition("T20 is defined for a draft that holds links")
    return _landed(ctx, attempt_n, outcome, ticket_key, ticket_url, ticketctl_attempt_id)


def _pending(links: tuple[Link, ...]) -> tuple[Link, ...]:
    return tuple(replace(link, step="pending") for link in links)


def _landed(
    ctx: _Ctx,
    attempt_n: int,
    outcome: str,
    ticket_key: str,
    ticket_url: str | None,
    ticketctl_attempt_id: str | None,
) -> Applied:
    row = _row(ctx)
    attempt = _unresolved(row, attempt_n)
    if outcome not in ("created", "reused"):
        raise ValueError("ticketctl exit 0 gives created or reused")
    _keep_ticketctl_id(attempt, ticketctl_attempt_id)
    _resolve(
        ctx,
        attempt_n,
        outcome,
        ticket_key=ticket_key,
        ticketctl_attempt_id=ticketctl_attempt_id,
    )
    # One ticket per generation: the other unknown attempts of it name the same ticket, so
    # the stored status always agrees with rest_status.
    drafts.resolve_unknown_attempts(ctx.conn, ctx.draft_id, row.generation, ticket_key)
    sprint = row.sprint
    if _requested(sprint):
        sprint = replace(sprint, step="pending")
    changes: dict[str, object] = {
        "created_key": ticket_key,
        "created_url": ticket_url,
        "sprint": sprint,
        "status": "sprint_failed" if sprint.step in _SPRINT_DONE_STEPS else "created",
    }
    if row.links:
        changes["links"] = _pending(row.links)
    _write(ctx, changes)
    if row.links:
        _settle_status(ctx)
    return _done(ctx)


def _fail_attempt(ctx: _Ctx, *, attempt_n: int, ticketctl_attempt_id: str | None = None) -> Applied:
    """T12 and T13: a definite refusal; the status falls back to ``rest_status``."""
    attempt = _unresolved(_row(ctx), attempt_n)
    _keep_ticketctl_id(attempt, ticketctl_attempt_id)
    _resolve(ctx, attempt_n, "failed", ticketctl_attempt_id=ticketctl_attempt_id)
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
    if _row(ctx).links:
        raise UndefinedTransition("a draft that holds links is moved by T21, not T15")
    return _accepted(ctx, ticket_key, ticket_url, again, sprint_selector, None)


def _t21(
    ctx: _Ctx,
    *,
    ticket_key: str,
    ticket_url: str | None = None,
    again: bool = False,
    sprint_selector: str | None = None,
    links: object = None,
) -> Applied:
    """T15 for a draft that holds links: every link step is set ``pending`` in the same
    transaction; under ``--again`` the call's ``--link`` values replace the list (as T25 does)."""
    row = _row(ctx)
    _flag(again, "again")
    if not row.links and not (again and links):
        raise UndefinedTransition("T21 is defined for a draft that holds links")
    return _accepted(ctx, ticket_key, ticket_url, again, sprint_selector, links)


def _accepted(
    ctx: _Ctx,
    ticket_key: str,
    ticket_url: str | None,
    again: bool,
    sprint_selector: str | None,
    links: object,
) -> Applied:
    row = _row(ctx)
    _check_again(row, again, sprint_selector)
    if links is not None and not again:
        raise ValueError("a links list is given with --again only (T9 saves a plain one)")
    if row.status in ("created", "sprint_failed", "links_failed") and not again:
        raise UndefinedTransition(f"T15 is defined for status {row.status} under --again only")
    sprint = row.sprint
    changes: dict[str, object] = {}
    held = row.links
    if again:
        changes = _again_changes(row, sprint_selector, links)
        sprint = Sprint(selector=sprint_selector)
        held = cast("tuple[Link, ...]", changes.get("links", row.links))
    if _requested(sprint):
        sprint = replace(sprint, step="pending")
    changes.update({"created_key": ticket_key, "created_url": ticket_url, "sprint": sprint})
    if held:
        changes["links"] = _pending(held)
    _write(ctx, changes)
    # `accept` resolves the attempts of the generation the row had before `--again` bumped it.
    resolved = drafts.resolve_unknown_attempts(ctx.conn, ctx.draft_id, row.generation, ticket_key)
    _settle_status(ctx)
    return _done(ctx, resolved=resolved)


# --- T16, T17 ---------------------------------------------------------------------------


def _sprint_step(
    ctx: _Ctx,
    step: str,
    sprint_id: str | None,
    sprint_name: str | None,
    board: str | None,
    selector: str | None = None,
) -> Applied:
    drafts._check_pattern(sprint_id, drafts.SPRINT_ID_RE, "sprint id")
    drafts._check_pattern(selector, drafts.SPRINT_SELECTOR_RE, "sprint selector")
    drafts._check_text(sprint_name, "sprint name")
    drafts._check_text(board, "sprint board")
    row = _row(ctx)
    if row.created_key is None:
        raise UndefinedTransition("a sprint step needs a created ticket")
    sprint = replace(
        row.sprint,
        step=step,
        selector=selector if selector is not None else row.sprint.selector,
        id=sprint_id if sprint_id is not None else row.sprint.id,
        name=sprint_name if sprint_name is not None else row.sprint.name,
        board=board if board is not None else row.sprint.board,
    )
    _write(
        ctx,
        {"sprint": sprint, "status": "sprint_failed" if step in _SPRINT_DONE_STEPS else "created"},
    )
    if row.links:  # T16 and T17 end in rest_status for a draft that holds links
        _settle_status(ctx)
    return _done(ctx)


def _t16(
    ctx: _Ctx,
    *,
    step: str = "failed",
    sprint_id: str | None = None,
    sprint_name: str | None = None,
    board: str | None = None,
    selector: str | None = None,
) -> Applied:
    if step not in _SPRINT_DONE_STEPS:
        raise ValueError("a sprint step that fails or does not finish is failed or pending")
    return _sprint_step(ctx, step, sprint_id, sprint_name, board, selector)


def _t17(
    ctx: _Ctx,
    *,
    succeeded: bool,
    sprint_id: str | None = None,
    sprint_name: str | None = None,
    board: str | None = None,
    selector: str | None = None,
) -> Applied:
    _flag(succeeded, "succeeded")
    return _sprint_step(
        ctx, "done" if succeeded else "failed", sprint_id, sprint_name, board, selector
    )


# --- T22 to T26 (the link step, D-38) -------------------------------------------------------


def _check_link_n(row: Draft, n: object) -> int:
    if type(n) is not int or not 1 <= n <= len(row.links):
        raise ValueError("a link number names one of the draft's links")
    return n


def _t22(ctx: _Ctx, *, n: int, step: str) -> Applied:
    """A link of a full create's link step ends: ``done`` or ``failed``; a link not started
    stays ``pending``; the status is ``rest_status``."""
    row = _row(ctx)
    number = _check_link_n(row, n)
    if step not in ("done", "failed"):
        raise ValueError("a link step ends done or failed")
    if row.created_key is None:
        raise UndefinedTransition("a link step needs a created ticket")
    links = list(row.links)
    links[number - 1] = replace(links[number - 1], step=step)
    _write(ctx, {"links": tuple(links)})
    _settle_status(ctx)
    return _done(ctx)


def _t23(
    ctx: _Ctx,
    *,
    links: object = None,
    n: int | None = None,
    step: str | None = None,
    sprint: Mapping[str, Any] | None = None,
) -> Applied:
    """A link-only run: the ``links`` edit after the human's yes (once), then each link's result
    (once per link); no attempt. The edit replaces the links that are not ``done`` and sets the
    new ones ``pending``. ``sprint`` records the sprint step of a sprint-only run on a
    ``links_failed`` draft as T17 does (the status moves through ``rest_status``)."""
    row = _row(ctx)
    if row.created_key is None:
        raise UndefinedTransition("a link-only run needs a created ticket")
    if sprint is not None:
        if links is not None or n is not None or step is not None:
            raise ValueError("the sprint step is recorded on its own")
        return _sprint_step(ctx, **sprint)
    if (links is None) == (n is None):
        raise ValueError("a link-only transition records the edit or one link's result")
    if links is not None:
        drafts._check_links(links)
        kept = tuple(link for link in row.links if link.step == "done")
        fresh = tuple(
            replace(link, step="pending")
            for link in links  # pyright: ignore[reportGeneralTypeIssues, reportUnknownVariableType]
            if not any(drafts.same_link(link, done) for done in kept)  # pyright: ignore[reportUnknownArgumentType]
        )
        merged = (*kept, *fresh)
        if len(merged) > drafts.LINKS_MAX:
            raise ValueError("a draft holds at most 5 links")
        _write(ctx, {"links": merged, "overrides": _with_name(row.overrides, "links")})
    else:
        number = _check_link_n(row, n)
        if step not in ("done", "failed"):
            raise ValueError("a link step ends done or failed")
        links_now = list(row.links)
        links_now[number - 1] = replace(links_now[number - 1], step=step)
        _write(ctx, {"links": tuple(links_now)})
    _settle_status(ctx)
    return _done(ctx)


def _with_name(names: tuple[str, ...], name: str) -> list[str]:
    return list(dict.fromkeys((*names, name)))


# --- T18, T19 ---------------------------------------------------------------------------
#
# The caller (the gate, #11 and #12) computes ``live``, ``locked`` and ``teardown_failed``
# and the ``cutoff``; this module only checks their types. For the status ``unknown`` the
# caller must treat an in-flight create as live.


def _delete_row(ctx: _Ctx) -> None:
    """Delete the draft and its lease row in the transaction (a crashed holder's row too).

    The holder's own later ``Lease.release`` then finds no row and returns False.
    """
    drafts.delete_draft(ctx.conn, ctx.draft_id)
    ctx.conn.execute("DELETE FROM lease WHERE draft_id = ?", (ctx.draft_id,))


def _delete(ctx: _Ctx, teardown_failed: bool) -> Applied:
    row = _row(ctx)
    if teardown_failed:  # the row stays so that a later discard or prune retries
        return Applied(ctx.tid, row.status, row, False, refusal="teardown_failed")
    _delete_row(ctx)
    return Applied(ctx.tid, row.status, None, True)


def _t18(ctx: _Ctx, *, live: bool, teardown_failed: bool = False) -> Applied:
    _flag(live, "live")
    _flag(teardown_failed, "teardown_failed")
    if live:
        raise Refused("refused", "live", "the draft is live")
    return _delete(ctx, teardown_failed)


def _t19(
    ctx: _Ctx, *, live: bool, locked: bool, cutoff: str, teardown_failed: bool = False
) -> Applied:
    _flag(live, "live")
    _flag(locked, "locked")
    _flag(teardown_failed, "teardown_failed")
    stamp = _cutoff(cutoff)
    row = _row(ctx)
    if locked:
        raise Refused("unavailable", "locked", "the draft's lease is held")
    if live:
        raise Refused("refused", "live", "the draft is live")
    if not row.updated_at < stamp:
        raise Refused("refused", "retained", "the draft is within its retention")
    return _delete(ctx, teardown_failed)


def _spec(
    tid: str,
    sources: set[str] | frozenset[str],
    targets: set[str],
    attempts: str,
    generation: str,
    run: Callable[..., Applied],
    outcomes: set[str] | None = None,
    resolves_others: bool = False,
) -> Spec:
    return Spec(
        tid,
        frozenset(sources),
        frozenset(targets),
        attempts,
        generation,
        run,
        frozenset(outcomes or ()),
        resolves_others,
    )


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
            {"unknown"},
        ),
        _spec(
            "T11",
            {"unknown"},
            {"created", "sprint_failed"},
            "resolve_one",
            _SAME,
            _t11,
            {"created", "reused"},
            True,
        ),
        _spec("T12", {"unknown"}, {"rest_status"}, "resolve_one", _SAME, _fail_attempt, {"failed"}),
        _spec("T13", {"unknown"}, {"rest_status"}, "resolve_one", _SAME, _fail_attempt, {"failed"}),
        _spec("T14", {"unknown"}, {"unknown"}, "none", _SAME, _t14),
        _spec(
            "T15",
            {"ready", "unknown", "created", "sprint_failed"},
            {"rest_status"},
            "resolve_all",
            _AGAIN,
            _t15,
            {"reused"},
        ),
        _spec("T16", {"created", "sprint_failed"}, {"sprint_failed"}, "none", _SAME, _t16),
        _spec(
            "T17", {"created", "sprint_failed"}, {"created", "sprint_failed"}, "none", _SAME, _t17
        ),
        _spec("T18", _ALL, {"deleted"}, "delete", _SAME, _t18),
        _spec("T19", _ALL, {"deleted"}, "delete", _SAME, _t19),
        _spec(
            "T20",
            {"unknown"},
            {"rest_status"},
            "resolve_one",
            _SAME,
            _t20,
            {"created", "reused"},
            True,
        ),
        _spec(
            "T21",
            {"ready", "unknown", "created", "sprint_failed", "links_failed"},
            {"rest_status"},
            "resolve_all",
            _AGAIN,
            _t21,
            {"reused"},
        ),
        _spec("T22", {"sprint_failed", "links_failed"}, {"rest_status"}, "none", _SAME, _t22),
        _spec(
            "T23",
            {"created", "sprint_failed", "links_failed"},
            {"rest_status"},
            "none",
            _SAME,
            _t23,
        ),
        _spec("T24", {"links_failed"}, {"unchanged"}, "none", _SAME, _t9),
        _spec("T25", {"links_failed"}, {"unknown"}, "insert", _AGAIN, _t10, {"unknown"}),
        _spec("T26", {"links_failed"}, {"unchanged"}, "none", _SAME, _t8),
    )
}


# --- apply ------------------------------------------------------------------------------


def _check_expectations(status: object, generation: object) -> None:
    if status is not None and (type(status) is not str or status not in drafts.STATUSES):
        raise ValueError("expect_status is a status")
    if generation is not None:
        drafts._check_generation(generation)


def _begin(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        if _is_busy(exc):
            raise StateError("unavailable", 12, "state.db is busy; retry later") from None
        raise StateError("internal", 1, "state.db refused the transaction") from None


def apply(
    conn: sqlite3.Connection,
    draft_id: str,
    transition: str,
    *,
    check_lease: Callable[[sqlite3.Connection], None],
    expect_status: str | None = None,
    expect_generation: int | None = None,
    **inputs: Any,
) -> Applied:
    """Apply ``transition`` to the draft in one ``BEGIN IMMEDIATE`` transaction.

    Raises ``UndefinedTransition`` for a name or (status, transition) pair the table does
    not define, ``NoSuchDraft``, ``Refused`` for the interface's named refusals,
    ``LostRace`` when the row is not the one the caller was granted or observed, and
    ``ValueError`` or ``TypeError`` for an invalid or undeclared input. An ``sqlite3.Error``
    becomes an internal ``StateError`` (busy: ``unavailable``). Whatever is raised, nothing
    was written. ``check_lease`` is required and is the lease seam (see the module
    docstring); pass ``NO_LEASE`` on purpose where no lease applies.
    ``expect_status`` and ``expect_generation`` make the call conditional on the row the
    caller observed (not for T1, which has no row).
    """
    spec = TABLE.get(transition) if type(transition) is str else None
    if spec is None:
        raise UndefinedTransition("the transition is not defined")
    drafts._check_draft_id(draft_id)
    if not callable(check_lease):
        raise ValueError("check_lease is a callable (pass NO_LEASE for none)")
    _check_expectations(expect_status, expect_generation)
    if spec.id == "T1" and (expect_status is not None or expect_generation is not None):
        raise ValueError("T1 has no row to expect")
    if conn.in_transaction:
        raise StateError("internal", 1, "a transition needs a connection with no open transaction")
    _begin(conn)
    try:
        check_lease(conn)
        row = drafts.get_draft(conn, draft_id)
        if spec.id == "T1":
            if row is not None:
                raise UndefinedTransition("T1 is defined for a draft that does not exist yet")
        elif row is None:
            raise NoSuchDraft()
        else:
            if expect_status is not None and row.status != expect_status:
                raise LostRace("the draft changed since the caller read it")
            if expect_generation is not None and row.generation != expect_generation:
                raise LostRace("the draft changed since the caller read it")
            if row.status not in spec.sources:
                raise UndefinedTransition(f"{spec.id} is not defined for status {row.status}")
        result = spec.run(_Ctx(conn, draft_id, row, spec.id), **inputs)
        conn.execute("COMMIT")
        return result
    except BaseException as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if isinstance(exc, sqlite3.Error):
            raise StateError("internal", 1, "state.db refused the transition") from None
        raise


def undo_continue(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    check_lease: Callable[[sqlite3.Connection], None],
    before: Draft,
    run_token: str,
) -> bool:
    """Undo T3 for a run that never existed (the T4 outcome: the draft is as it was).

    The ``origin`` goes back to what ``before`` had, and a ``failed`` or ``abandoned`` draft
    without an artifact gets its stored status and failure back. The run token stays the new
    one (it is never printed) and a cleared agent id stays cleared. Returns True when the
    status went back (the caller logs the reverse ``draft_state`` event). Conditional on the
    run token ``run_token`` T3 wrote; the lease is checked in the same transaction.
    """
    if conn.in_transaction:
        raise StateError("internal", 1, "a transition needs a connection with no open transaction")
    _begin(conn)
    try:
        check_lease(conn)
        row = drafts.get_draft(conn, draft_id)
        if row is None:
            raise NoSuchDraft()
        if row.run_token != run_token:
            raise LostRace("the draft belongs to another run")
        changes: dict[str, object] = {}
        if row.origin != before.origin:
            changes["origin"] = before.origin
        status_back = before.artifact is None and before.status in ("failed", "abandoned")
        if status_back and row.status == "drafting":
            changes["status"] = before.status
            changes["failure"] = before.failure
        else:
            status_back = False
        if changes:
            expect = {"status": row.status, "generation": row.generation}
            if not drafts.update_draft(conn, draft_id, changes, expect=expect):
                raise LostRace("the draft changed while the transition ran")
        conn.execute("COMMIT")
        return status_back
    except BaseException as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if isinstance(exc, sqlite3.Error):
            raise StateError("internal", 1, "state.db refused the transition") from None
        raise
