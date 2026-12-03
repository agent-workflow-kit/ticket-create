"""``list``, ``show`` and ``discard`` (interface: list and show, discard) and what ``prune`` shares.

* ``list`` and ``show`` are read-only: they take no lease and write nothing. ``list`` finds each
  draft's agent through ``gate.find_agent`` (``--no-agents`` skips that) and presents a
  ``drafting`` row that no process holds and that has no live agent as ``orphan``. An agent
  lookup that fails is ``unknown`` in ``list`` and a missing hint in ``show``, never an error.
* ``discard`` resolves every reference first (an unknown or ambiguous one exits before anything
  is touched), asks once, and then takes each draft through ``gate.enter``: a live draft is a
  refused item, a failed agent lookup ends the call with exit 12 (the items already done are in
  the result). The agent found is torn down before the row is deleted (T18); a failed teardown
  keeps the row.

The program that is run is always agent-spawn, through ``gate.AgentSpawn`` with the short
environment of ``siblings.child_env``; a stored agent id reaches an argument vector only after
the gate's grammar check. Nothing printed or logged holds a title, body or note except the
sanitized human text and the ``show`` output the human asked for.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from typing import Any, Final

from . import drafts, gate, lease, log, siblings, terminal, transitions
from .draft_ids import resolve_all, resolve_draft_id
from .drafts import Draft
from .errors import CliError, not_found, usage_error
from .gate import Agent, AgentLookupError, AgentSpawn
from .runtime import Context, Outcome
from .state import StateError, Store, open_store

TEARDOWN_MIN_TIMEOUT: Final = 120.0
TEARDOWN_MAX_OUTPUT: Final = 1024 * 1024


# --- seams ------------------------------------------------------------------------------------


def make_spawn(ctx: Context) -> AgentSpawn:
    """agent-spawn with the short child environment (never the caller's credentials)."""
    return AgentSpawn(env=siblings.child_env(ctx.env))


def ask(question: str) -> bool:
    """One yes-or-no question on ``/dev/tty`` through the shared prompt (``terminal.prompt``).

    Only ``y`` or ``yes`` accepts. With no terminal this is exit 13 ``needs_human``; EOF, a
    paste, extra input and anything else decline; Ctrl-C (and SIGHUP or SIGTERM) raises
    :class:`~ticket_create.terminal.SignalExit` after the terminal is restored.
    """
    with terminal.raise_on_signals(), terminal.open_tty() as tty:
        return terminal.prompt(tty, question)


# --- shared helpers ---------------------------------------------------------------------------


def cli_error(exc: StateError) -> CliError:
    """A state, lease or transition error as the command's error."""
    reason = exc.reason if isinstance(exc, transitions.TransitionError) else None
    return CliError(exc.code, exc.message, reason=reason)


def open_state(ctx: Context) -> Store:
    try:
        return open_store(ctx.env)
    except StateError as exc:
        raise cli_error(exc) from None


def agent_state(agent: Agent | None) -> str:
    """``live``, ``parked`` or ``none`` (no agent, or one that was torn down)."""
    if agent is None or agent.status == "torn_down":
        return "none"
    return "live" if agent.live else "parked"


def teardown(spawn: AgentSpawn, agent_id: str, draft_id: str, writer: log.LogWriter) -> bool:
    """``agent-spawn teardown AGENT_ID``: True for exit 0 or 10 (gone); nothing is echoed."""
    if not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
        return False
    done = spawn.run(
        [spawn.program, "teardown", agent_id],
        env=spawn.env,
        timeout=max(spawn.timeout, TEARDOWN_MIN_TIMEOUT),
        max_output=TEARDOWN_MAX_OUTPUT,
    )
    writer.try_append(
        "lower_call",
        level="info",
        tool="agent-spawn",
        call="teardown",
        exit_code=done.returncode,
        draft_id=draft_id,
    )
    return not done.timed_out and not done.not_found and done.returncode in (0, 10)


def release(entered: gate.Entered, conn: Any) -> None:
    try:
        entered.release(conn)
    except StateError:
        pass  # the answer is already known; an unreleased lease expires


def log_command(
    writer: log.LogWriter,
    name: str,
    code: int,
    started: float,
    counts: dict[str, int],
    draft_id: str | None = None,
) -> None:
    fields: dict[str, Any] = {
        "command": name,
        "exit_code": code,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    if draft_id is not None:
        fields["draft_id"] = draft_id
    nonzero = {k: v for k, v in counts.items() if v}
    if nonzero:
        fields["counts"] = nonzero
    writer.try_append("command", level="info" if code == 0 else "warn", **fields)


def one_line(text: str | None) -> str:
    return " ".join((text or "").split())


# --- list -------------------------------------------------------------------------------------


def _wanted(args: argparse.Namespace) -> tuple[set[str] | None, set[str] | None]:
    """The stored statuses to read and the presented statuses to keep (``None``: all)."""
    chosen: set[str] = set(args.status or ())
    if chosen:
        return {"drafting" if s == "orphan" else s for s in chosen}, chosen
    if args.all:
        return None, None
    return set(drafts.STATUSES) - {"created"}, None


def _list_row(row: Draft, shown: str, agent: str | None) -> dict[str, Any]:
    return {
        "draft_id": row.draft_id,
        "status": shown,
        "origin": row.origin,
        "site": row.site,
        "project": row.project,
        "type": row.type,
        "title": row.title,
        "failure": drafts.failure_json(row.failure),
        "created_key": row.created_key,
        "agent_id": row.agent_id,
        "agent": agent,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def run_list(ctx: Context, args: argparse.Namespace) -> Outcome:
    spawn = make_spawn(ctx)
    stored, shown_filter = _wanted(args)
    rows: list[dict[str, Any]] = []
    try:
        with open_state(ctx) as store:
            conn = store.conn
            for draft_id in drafts.draft_ids_newest(conn, statuses=stored, origin=args.origin):
                row = drafts.get_draft(conn, draft_id)
                if row is None:
                    continue  # deleted since the id read
                agent: str | None = None
                if not args.no_agents:
                    try:
                        agent = agent_state(gate.find_agent(row, spawn))
                    except AgentLookupError:
                        agent = "unknown"
                shown = row.status
                if (
                    shown == "drafting"
                    and agent not in ("live", "unknown")
                    and not lease.is_held(conn, draft_id)
                ):
                    shown = "orphan"
                if shown_filter is not None and shown not in shown_filter:
                    continue
                rows.append(_list_row(row, shown, agent))
                if len(rows) >= args.limit:
                    break
    except StateError as exc:
        raise cli_error(exc) from None
    lines = [
        f"{r['draft_id'][:8]}  {r['status']:<13} {r['agent'] or '-':<8} {r['updated_at']}  "
        f"{r['site']}/{r['project']}  {one_line(r['title'])}"
        for r in rows
    ]
    return Outcome(
        result={"drafts": rows}, text="\n".join(lines) + "\n" if lines else "no drafts\n"
    )


# --- show -------------------------------------------------------------------------------------


def _field_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


def _show_text(doc: dict[str, Any], hint: bool) -> str:
    lines = [f"draft: {doc['draft_id']}"]
    for key in ("status", "origin", "site", "project", "type", "repo", "parent", "assignee"):
        lines.append(f"{key}: {_field_text(doc[key])}")
    lines.append(f"title: {one_line(doc['title'])}")
    lines.append(f"ticket_labels: {_field_text(doc['ticket_labels'])}")
    lines.append(f"generation: {doc['generation']}")
    lines.append(f"created_key: {_field_text(doc['created_key'])}")
    lines.append(f"agent_id: {_field_text(doc['agent_id'])}")
    if doc["failure"] is not None:
        lines.append(f"failure: {_field_text(doc['failure'])}")
    lines.append(f"created_at: {doc['created_at']}")
    lines.append(f"updated_at: {doc['updated_at']}")
    sizes = doc["sizes"]
    lines.append(f"sizes: title {sizes['title']}, body {sizes['body']}")
    lines.append(f"body_sha256: {_field_text(doc['body_sha256'])}")
    lines.append(f"attempts: {len(doc['attempts'])}")
    for a in doc["attempts"]:
        lines.append(
            f"  {a['n']}: generation {a['generation']} {a['outcome']} "
            f"{_field_text(a['ticket_key'])} {a['started_at']}"
        )
    if doc["links"]:
        for n, link in enumerate(doc["links"], 1):
            lines.append(
                f"link {n}: {one_line(link['type'])} {link['direction']} {link['other']} "
                f"{link['step']}"
            )
        done = sum(1 for link in doc["links"] if link["step"] == "done")
        lines.append(f"links: {done} done of {len(doc['links'])}")
    if hint:
        lines.append(f"agent-spawn show {doc['agent_id']} shows the session's last report")
    if "body_md" in doc:
        lines.append("body:")
        lines.append(_field_text(doc["body_md"]))
    return "\n".join(lines) + "\n"


def run_show(ctx: Context, args: argparse.Namespace) -> Outcome:
    spawn = make_spawn(ctx)
    try:
        with open_state(ctx) as store:
            draft_id = resolve_draft_id(args.draft_id, drafts.draft_ids(store.conn))
            row = drafts.get_draft(store.conn, draft_id)
    except StateError as exc:
        raise cli_error(exc) from None
    if row is None:
        raise not_found(draft_id)
    if args.field is not None:
        full = drafts.draft_json(row, include_body=True)
        if args.field not in full:
            raise usage_error("invalid_argument", "unknown field name")
        return Outcome(result={}, text=_field_text(full[args.field]) + "\n")
    doc = drafts.draft_json(row, include_body=args.body)
    hint = False
    if row.agent_id is not None:
        try:
            hint = agent_state(gate.find_agent(row, spawn)) == "parked"
        except AgentLookupError:
            hint = False  # an unknown agent shows no hint, and never fails a read
    return Outcome(result={"draft": doc}, text=_show_text(doc, hint))


# --- discard ----------------------------------------------------------------------------------


Item = dict[str, Any]


def _item(draft_id: str, result: str, reason: str | None, agent: str, csession: str | None) -> Item:
    return {
        "draft_id": draft_id,
        "result": result,
        "reason": reason,
        "agent": agent,
        "csession_id": csession,
    }


def _item_text(items: list[Item]) -> str:
    lines: list[str] = []
    for i in items:
        if i["result"] == "refused":
            lines.append(f"{i['draft_id']}: refused ({i['reason']}), the draft is kept")
        elif i["result"] == "teardown_failed" and i["agent"] == "torn_down":
            lines.append(
                f"{i['draft_id']}: the agent was torn down but the draft could not be deleted, "
                "the draft is kept (run discard or prune again)"
            )
            if i["csession_id"] is not None:
                lines.append(f"  claude-session forget --purge {i['csession_id']}")
        elif i["result"] == "teardown_failed":
            lines.append(
                f"{i['draft_id']}: the agent could not be torn down, the draft is kept "
                "(run discard or prune again)"
            )
        else:
            lines.append(f"{i['draft_id']}: discarded")
            if i["csession_id"] is not None:
                lines.append(f"  claude-session forget --purge {i['csession_id']}")
    return "\n".join(lines) + "\n"


def _discard_one(
    store: Store,
    draft_id: str,
    spawn: AgentSpawn,
    ctx: Context,
    writer: log.LogWriter,
) -> Item:
    conn = store.conn
    try:
        entered = gate.enter(
            store,
            draft_id,
            gate.Request("discard"),
            spawn=spawn,
            opener=lambda: open_store(ctx.env),
            on_event=log.lease_callback(writer),
        )
    except CliError as err:
        if err.code == "refused" and err.reason == "live":
            return _item(draft_id, "refused", "live", "none", None)
        raise
    state, failed, csession = "none", False, None
    try:
        agent = gate.find_agent(entered.row, spawn)
        if agent is not None and agent.live:
            return _item(draft_id, "refused", "live", "none", None)  # went live after the gate
        csession = agent.csession_id if agent is not None else None
        if agent is not None and agent.status != "torn_down":
            failed = not teardown(spawn, agent.agent_id, draft_id, writer)
            state = "teardown_failed" if failed else "torn_down"
        try:
            transitions.apply(
                conn,
                draft_id,
                "T18",
                check_lease=entered.check_lease,
                expect_status=entered.row.status,
                live=False,
                teardown_failed=failed,
            )
        except StateError:
            if state != "torn_down":
                raise
            failed = True  # the agent is gone but the row stays: report the item, never lose it
    finally:
        release(entered, conn)
    return _item(draft_id, "teardown_failed" if failed else "discarded", None, state, csession)


def _question(statuses: list[str]) -> str:
    note = " (a ticket may exist for an unknown draft)" if "unknown" in statuses else ""
    return f"Discard {len(statuses)} draft(s)?{note} [y/N] "


def _with_items(err: CliError, items: list[Item]) -> CliError:
    """``err`` carrying the items done so far (the document with ``error`` as its member)."""
    return CliError(
        err.code,
        err.message,
        reason=err.reason,
        details=err.details,
        draft_id=err.draft_id,
        retryable=err.retryable,
        outcome_unknown=err.outcome_unknown,
        result={"results": items},
        text=_item_text(items),
    )


def run_discard(ctx: Context, args: argparse.Namespace) -> Outcome:
    started = time.monotonic()
    spawn = make_spawn(ctx)
    items: list[Item] = []
    try:
        with open_state(ctx) as store:
            ids = resolve_all(args.draft_ids, drafts.draft_ids(store.conn))
            statuses: list[str] = []
            for draft_id in ids:
                row = drafts.get_draft(store.conn, draft_id)
                if row is None:
                    raise not_found(draft_id)
                statuses.append(row.status)
            if not args.yes and not ask(_question(statuses)):  # commands._check_discard: a human
                raise CliError("refused", "discard was declined", reason="declined")
            writer = log.open_log(store.paths.root)
            error: CliError | None = None
            try:
                with terminal.raise_on_signals():
                    for draft_id in ids:
                        items.append(_discard_one(store, draft_id, spawn, ctx, writer))
            except StateError as exc:
                error = cli_error(exc)
            except CliError as err:
                error = err
            except terminal.SignalExit as sig:  # the lease is released; log what was done so far
                counts = {r: sum(1 for i in items if i["result"] == r) for r in _RESULTS}
                log_command(writer, "discard", sig.code, started, counts)
                raise
            counts = {r: sum(1 for i in items if i["result"] == r) for r in _RESULTS}
            refused = _outcome_error(items)
            if error is None or (refused is not None and refused.code == "refused"):
                error = refused  # a refused item wins whatever else happened
            log_command(
                writer,
                "discard",
                error.exit_code if error else 0,
                started,
                counts,
                ids[0] if len(ids) == 1 else None,
            )
    except StateError as exc:
        raise cli_error(exc) from None
    if error is None:
        return Outcome(result={"results": items}, text=_item_text(items))
    raise _with_items(error, items) if items else error


_RESULTS: Final = ("discarded", "refused", "teardown_failed")


def _outcome_error(items: list[Item]) -> CliError | None:
    """Exit 20 for any refused item, else exit 12 for a failed teardown, else ``None``."""
    refused = sum(1 for i in items if i["result"] == "refused")
    if refused:
        return CliError("refused", f"{refused} draft(s) are live and were kept", reason="live")
    failed = [i for i in items if i["result"] == "teardown_failed"]
    if failed:
        # agent "torn_down": the teardown worked and only the row could not be deleted
        message = (
            "an agent was torn down but its draft could not be deleted; the draft was kept"
            if all(i["agent"] == "torn_down" for i in failed)
            else "an agent could not be torn down; its draft was kept"
        )
        return CliError("lower_failed", message, details={"tool": "agent-spawn"})
    return None
