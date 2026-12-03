"""The gate: one ``enter`` for ``create``, ``discard``, ``prune`` and ``draft --continue``.

Interface: Gate, Labels and Lower tool exits; design D-23 and D-32.

* :func:`gate` is the pure Gate table: a status and a request give a :class:`Decision`.
* :func:`refuse_if_live` and :func:`is_live` are the live check. ``create`` refuses only
  ``drafting`` (``draft_not_ready``, no agent lookup); every other command refuses any live
  status (``live``, exit 20), where live is a lease held by a live process or an agent in
  ``launching``, ``live`` or ``tearing_down``.
* :func:`find_agent` asks agent-spawn: the stored agent id first (exit 10 is no agent), else
  a label lookup (exactly one agent of kind ``draft-ticket`` that is not torn down). Any
  failure, a timeout, unreadable output or two hits raises :class:`AgentLookupError` (exit 12
  ``lower_failed``): an error is never read as "no agent".
* :func:`enter` reads the row, refuses if live or if the Gate table refuses (both before any
  lease, so a live ``drafting`` draft is 20, not 12), takes the lease, reads the row again,
  refuses again (our own lease does not count as live) and returns an :class:`Entered`. A
  refusal under the lease releases it.

agent-spawn runs through ``gateway.run`` only, with the explicit environment of the
:class:`AgentSpawn` the caller builds. Draft ids and prefixes come from argv: a prefix is
resolved against the stored ids (never through SQL ``LIKE``), and a stored agent id is
checked against the agent id grammar before it reaches an argument vector.

Callers: ``prune`` catches :class:`AgentLookupError` (skip, reason ``agent_unknown``) and the
``live`` refusal (skip); ``list`` calls :func:`find_agent` itself and shows ``unknown`` on an
:class:`AgentLookupError`; ``draft --continue`` and ``discard`` let both propagate.
The handlers of ``discard`` and ``prune`` (``manage.py``, ``prune.py``) call ``enter``.
``draft --continue`` (``draft_continue.py``) calls ``enter(..., Request("continue"))``.
``create`` (``create.py``) calls ``enter(..., Request("create", again=..., sprint=...))``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from . import drafts, gateway, lease, transitions
from .draft_ids import resolve_draft_id
from .drafts import Draft
from .errors import CliError, not_found
from .lease import Clock, Holder, Lease, LeaseHeld, ProcessTable
from .state import StateError, Store

__all__ = [
    "AGENT_KIND",
    "AGENT_LABEL_OWNER",
    "Agent",
    "AgentLookupError",
    "AgentSpawn",
    "Decision",
    "Entered",
    "Request",
    "enter",
    "find_agent",
    "gate",
    "is_live",
    "lookup_agent",
    "refuse_if_live",
]

AGENT_KIND: Final = "draft-ticket"
AGENT_LABEL_OWNER: Final = "owner=ticket-create"
CSESSION_ID_RE: Final = r"cs-[a-z2-7]{8}"
LOOKUP_TIMEOUT: Final = 30.0
MAX_LOOKUP_OUTPUT: Final = 4 * 1024 * 1024

AGENT_STATUSES: Final = frozenset({"launching", "live", "parked", "tearing_down", "torn_down"})
LIVE_AGENT_STATUSES: Final = frozenset({"launching", "live", "tearing_down"})

Command = Literal["create", "continue", "discard", "prune"]
COMMANDS: Final = ("create", "continue", "discard", "prune")


# --- the gate table -----------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """What the caller asked: a command (``create`` also has ``--again`` and ``--sprint``)."""

    command: Command
    again: bool = False
    sprint: bool = False
    link: bool = False

    def __post_init__(self) -> None:
        if self.command not in COMMANDS:
            raise ValueError("the command is create, continue, discard or prune")
        if (self.again or self.sprint or self.link) and self.command != "create":
            raise ValueError("--again, --sprint and --link belong to create")


@dataclass(frozen=True)
class Decision:
    """One cell of the Gate table: what runs (``plan``) or the refusal (``code``, ``reason``)."""

    allowed: bool
    plan: str | None = None
    code: str | None = None
    reason: str | None = None

    def error(self, draft_id: str | None = None) -> CliError | None:
        """The refusal as the error to raise, or ``None`` for an allowed cell."""
        if self.allowed:
            return None
        assert self.code is not None
        return CliError(
            self.code, _REFUSAL_TEXT[self.reason or ""], reason=self.reason, draft_id=draft_id
        )


_REFUSAL_TEXT: Final = {
    "draft_not_ready": "the draft is not ready",
    "already_created": "a ticket was already created for this draft",
    "live": "the draft is live",
    "invalid_combination": "--again needs a draft that has an attempt or a ticket",
}


def _allow(plan: str) -> Decision:
    return Decision(True, plan)


def _refuse(code: str, reason: str) -> Decision:
    return Decision(False, None, code, reason)


_NOT_READY: Final = _refuse("refused", "draft_not_ready")
_CREATED: Final = _refuse("refused", "already_created")

# status -> (create, create --again, create --sprint S, draft --continue, discard); the
# interface's Gate table, cell by cell (a test parses the interface and compares).
_TABLE: Final[dict[str, tuple[Decision, ...]]] = {
    "drafting": (_NOT_READY, _NOT_READY, _NOT_READY, _allow("continue"), _allow("discard")),
    "ready": (
        _allow("full_create"),
        _refuse("usage", "invalid_combination"),
        _allow("full_create_with_sprint"),
        _allow("continue"),
        _allow("discard"),
    ),
    "failed": (_NOT_READY, _NOT_READY, _NOT_READY, _allow("continue"), _allow("discard")),
    "abandoned": (_NOT_READY, _NOT_READY, _NOT_READY, _allow("continue"), _allow("discard")),
    "unknown": (
        _allow("full_create_same_key"),
        _allow("new_generation"),
        _allow("full_create_with_sprint"),
        _NOT_READY,
        _allow("discard_unknown"),  # its prompt says a ticket may exist
    ),
    "created": (
        _CREATED,
        _allow("new_generation"),
        _allow("sprint_only"),
        _CREATED,
        _allow("discard"),
    ),
    "sprint_failed": (
        _allow("sprint_only_stored"),
        _allow("new_generation"),
        _allow("sprint_only"),
        _CREATED,
        _allow("discard"),
    ),
    "links_failed": (
        _allow("links_only_stored"),
        _allow("new_generation"),
        _allow("sprint_only"),
        _CREATED,
        _allow("discard"),
    ),
}

# `create --link L` without `--sprint` or `--again` takes the `--sprint` cell for every status
# except these, where it is a link-only run (the sprint-only run runs first when the sprint step
# is not done, and goes on to the link-only run).
_LINK_CELLS: Final = {
    "created": _allow("links_only"),
    "sprint_failed": _allow("sprint_only_stored"),
    "links_failed": _allow("links_only"),
}


def gate(status: str, request: Request) -> Decision:
    """The Gate table cell for ``status`` and ``request`` (pure; the live check is separate).

    ``create --again`` wins over ``--sprint`` (a new generation carries the sprint). ``prune``
    allows every status: its retention is the transition's, not the gate's.
    """
    if type(status) is not str or status not in _TABLE:
        raise ValueError("unknown draft status")
    if request.command == "prune":
        return _allow("prune")
    cells = _TABLE[status]
    if request.command == "create":
        if request.again:
            return cells[1]
        if request.link and not request.sprint:
            return _LINK_CELLS.get(status, cells[2])
        return cells[2] if request.sprint else cells[0]
    return cells[3] if request.command == "continue" else cells[4]


# --- agent-spawn lookups --------------------------------------------------------------------


class AgentLookupError(CliError):
    """The agent lookup failed or was ambiguous: exit 12 ``lower_failed``, never "no agent"."""

    def __init__(self, message: str, *, draft_id: str | None = None) -> None:
        super().__init__(
            "lower_failed", message, details={"tool": "agent-spawn"}, draft_id=draft_id
        )


@dataclass(frozen=True)
class Agent:
    agent_id: str
    status: str
    kind: str | None
    labels: tuple[str, ...]
    csession_id: str | None = None  # claude-session's id; a malformed one reads as None

    @property
    def live(self) -> bool:
        return self.status in LIVE_AGENT_STATUSES


@dataclass(frozen=True)
class AgentSpawn:
    """How to run agent-spawn: the program, its explicit child environment and a timeout.

    ``env`` replaces the environment completely (``siblings.child_env`` builds a short one);
    ``run`` is the gateway's, replaceable only by a test double of the same signature.
    """

    env: Mapping[str, str]
    program: str = "agent-spawn"
    timeout: float = LOOKUP_TIMEOUT
    run: Callable[..., gateway.GatewayResult] = gateway.run

    def call(
        self, *args: str, draft_id: str, allow_exit: int | None = None
    ) -> dict[str, Any] | None:
        """One call; the parsed JSON object, or ``None`` for the exit ``allow_exit``.

        Any other failure raises :class:`AgentLookupError`; no output text is echoed.
        """
        done = self.run(
            [self.program, *args],
            env=self.env,
            timeout=self.timeout,
            max_output=MAX_LOOKUP_OUTPUT,
        )
        verb = args[0]
        if allow_exit is not None and done.returncode == allow_exit and not done.timed_out:
            return None
        if done.not_found:
            raise AgentLookupError(f"agent-spawn was not found ({verb})", draft_id=draft_id)
        if done.timed_out or done.returncode is None:
            raise AgentLookupError(f"agent-spawn {verb} did not run to the end", draft_id=draft_id)
        if not done.ok:
            raise AgentLookupError(
                f"agent-spawn {verb} failed (exit {done.returncode})", draft_id=draft_id
            )
        try:
            return gateway.parse_sibling_json(done.stdout)
        except gateway.SiblingOutputError:
            raise AgentLookupError(
                f"agent-spawn {verb} printed output that is not usable", draft_id=draft_id
            ) from None


def _agent(obj: object, draft_id: str) -> Agent:
    def bad() -> AgentLookupError:
        return AgentLookupError(
            "agent-spawn printed an agent record that is not usable", draft_id=draft_id
        )

    if not isinstance(obj, dict):
        raise bad()
    record: dict[str, Any] = obj  # pyright: ignore[reportUnknownVariableType]
    agent_id, status, kind, labels = (
        record.get(k) for k in ("agent_id", "status", "kind", "labels")
    )
    if type(agent_id) is not str or not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
        raise bad()
    if type(status) is not str or status not in AGENT_STATUSES:
        raise bad()
    if kind is not None and type(kind) is not str:
        raise bad()
    if not isinstance(labels, list) or not all(type(x) is str for x in labels):  # pyright: ignore[reportUnknownVariableType]
        raise bad()
    csession = record.get("csession_id")
    if type(csession) is not str or not re.fullmatch(CSESSION_ID_RE, csession):
        csession = None
    return Agent(agent_id, status, kind, tuple(labels), csession)  # pyright: ignore[reportUnknownArgumentType]


def find_agent(row: Draft, spawn: AgentSpawn) -> Agent | None:
    """The draft's agent: stored id first, else the label lookup; an error always raises."""
    return lookup_agent(row.draft_id, row.agent_id, spawn)


def lookup_agent(draft_id: str, agent_id: str | None, spawn: AgentSpawn) -> Agent | None:
    """:func:`find_agent` for a caller that has no row yet (the launch reads its own result)."""
    if agent_id is not None:
        if not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
            raise AgentLookupError("the stored agent id is not valid", draft_id=draft_id)
        doc = spawn.call("show", agent_id, "--json", draft_id=draft_id, allow_exit=10)
        if doc is None:
            return None  # exit 10: the record is gone
        agent = _agent(doc.get("agent"), draft_id)
        if agent.agent_id != agent_id:
            raise AgentLookupError("agent-spawn answered for another agent", draft_id=draft_id)
        return agent
    wanted = (AGENT_LABEL_OWNER, f"draft={draft_id}")
    doc = spawn.call(
        "list", "--label", wanted[0], "--label", wanted[1], "--json", draft_id=draft_id
    )
    assert doc is not None
    listed = doc.get("agents")
    if not isinstance(listed, list):
        raise AgentLookupError("agent-spawn list printed no agent list", draft_id=draft_id)
    agents = [_agent(a, draft_id) for a in listed]  # pyright: ignore[reportUnknownVariableType]
    hits = [
        a
        for a in agents
        if a.kind == AGENT_KIND and a.status != "torn_down" and all(w in a.labels for w in wanted)
    ]
    if len(hits) > 1:
        raise AgentLookupError("two agents carry the draft's labels", draft_id=draft_id)
    return hits[0] if hits else None


# --- the live check -----------------------------------------------------------------------------


def is_live(
    conn: sqlite3.Connection,
    row: Draft,
    spawn: AgentSpawn,
    *,
    own_lease: bool = False,
    clock: Clock = lease.SYSTEM_CLOCK,
    processes: ProcessTable = lease.SYSTEM_PROCESSES,
) -> bool:
    """A lease held by a live process, or an agent that is launching, live or tearing down.

    ``own_lease`` skips the lease test (the caller holds it). Raises
    :class:`AgentLookupError` on any lookup error.
    """
    if not own_lease and lease.is_held(conn, row.draft_id, clock=clock, processes=processes):
        return True
    agent = find_agent(row, spawn)
    return agent is not None and agent.live


def refuse_if_live(
    conn: sqlite3.Connection,
    row: Draft,
    request: Request,
    spawn: AgentSpawn,
    *,
    own_lease: bool = False,
    clock: Clock = lease.SYSTEM_CLOCK,
    processes: ProcessTable = lease.SYSTEM_PROCESSES,
) -> None:
    """Raise the exit-20 refusal when the draft is live for this command (see the module doc)."""
    if request.command == "create":
        if row.status == "drafting":  # live or orphan; no agent lookup
            raise _NOT_READY.error(row.draft_id)  # type: ignore[misc]
        return
    if is_live(conn, row, spawn, own_lease=own_lease, clock=clock, processes=processes):
        raise _refuse("refused", "live").error(row.draft_id)  # type: ignore[misc]


# --- enter -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entered:
    """A draft the gate let through: its row (read under the lease), the cell and the lease.

    ``lease`` is ``None`` for a call that takes none (``--dry-run``). Release it with
    :meth:`release` when the call ends.
    """

    row: Draft
    decision: Decision
    lease: Lease | None

    @property
    def check_lease(self) -> Callable[[sqlite3.Connection], None]:
        """The ``check_lease`` argument of ``transitions.apply``."""
        return self.lease.check_token if self.lease is not None else transitions.NO_LEASE

    def release(self, conn: sqlite3.Connection) -> None:
        if self.lease is not None:
            self.lease.release(conn)


def _read(conn: sqlite3.Connection, draft_id: str) -> Draft:
    row = drafts.get_draft(conn, draft_id)
    if row is None:
        raise not_found(draft_id)
    return row


def _refuse_all(
    conn: sqlite3.Connection,
    row: Draft,
    request: Request,
    spawn: AgentSpawn,
    **own: Any,
) -> Decision:
    """The live check, then the Gate table cell; raises the refusal."""
    refuse_if_live(conn, row, request, spawn, **own)
    decision = gate(row.status, request)
    error = decision.error(row.draft_id)
    if error is not None:
        raise error
    return decision


def enter(
    store: Store,
    draft_ref: str,
    request: Request,
    *,
    spawn: AgentSpawn,
    opener: Callable[[], Store],
    take_lease: bool = True,
    holder: Holder | None = None,
    clock: Clock = lease.SYSTEM_CLOCK,
    processes: ProcessTable = lease.SYSTEM_PROCESSES,
    on_event: Callable[[str, str], None] | None = None,
) -> Entered:
    """Read, refuse if live, take the lease, read again, refuse again, return.

    ``draft_ref`` is a full draft id or a prefix (exit 10 unknown, exit 21 ambiguous).
    ``take_lease=False`` (``--dry-run``) runs the first read and refusals only. Contention is
    exit 12 ``unavailable`` (``locked``). ``opener`` opens the renewal thread's own store.
    """
    conn = store.conn
    draft_id = resolve_draft_id(draft_ref, drafts.draft_ids(conn))
    row = _read(conn, draft_id)
    kw: dict[str, Any] = {"clock": clock, "processes": processes}
    decision = _refuse_all(conn, row, request, spawn, **kw)  # before the lease: 20, not 12
    if not take_lease:
        return Entered(row, decision, None)
    try:
        held = lease.acquire(
            store,
            draft_id,
            opener=opener,
            holder=holder,
            clock=clock,
            processes=processes,
            on_event=on_event,
        )
    except LeaseHeld:
        raise CliError(
            "unavailable",
            "the draft is in use by another process",
            reason="locked",
            draft_id=draft_id,
        ) from None
    try:
        row = _read(conn, draft_id)  # under the lease: catches a change since the first read
        decision = _refuse_all(conn, row, request, spawn, own_lease=True, **kw)
    except BaseException:
        try:
            held.release(conn)
        except StateError:
            pass  # the refusal is the answer; an unreleased lease expires
        raise
    return Entered(row, decision, held)
