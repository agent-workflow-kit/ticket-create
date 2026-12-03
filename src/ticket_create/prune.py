"""``prune [--dry-run]``: drafts past their retention, then old entries of the state directory.

Retention is per class and measured from ``updated_at``: ``retention.open`` for ``drafting``,
``ready``, ``failed`` and ``abandoned``, ``retention.done`` for ``created``, ``sprint_failed``,
``links_failed`` and ``unknown``. A draft within its retention is never read further and never printed. For an
expired one the call is bulk, so nothing fails it: a draft whose lease is held or whose agent is
live (``live``, ``locked``), whose agent lookup failed (``agent_unknown``) or whose agent could
not be torn down (``teardown_failed``) is a ``skipped`` result and its row stays. Every deletion
goes through ``gate.enter`` (``Request("prune")``) and T19, with the retention cutoff passed to
the transition, which checks it again under the lease.

The sweep removes entries older than a day in ``prompts/``, ``results/`` and ``tmp/``, decided
by ``lstat``: a symlink is removed itself and never followed, and a subdirectory that is itself
a symlink is not entered. A name outside the id grammar of the schema is reported by a hash.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import gate, lease, log, manage, terminal, transitions
from .errors import CliError
from .gate import AgentLookupError
from .runtime import Context, Outcome
from .state import StateError, Store, open_store

OPEN_STATUSES: Final = frozenset({"drafting", "ready", "failed", "abandoned"})
DAY_SECONDS: Final = 86400.0
ID_RE: Final = r"[A-Za-z0-9][A-Za-z0-9._:/#=+-]{0,255}"
EARLIEST: Final = "0001-01-01T00:00:00.000000Z"
SWEEPS: Final = (("prompt", "prompts"), ("result", "results"), ("tmp", "tmp"))

Result = dict[str, Any]


def _result(object_type: str, ident: str, result: str, reason: str | None = None) -> Result:
    return {"object_type": object_type, "id": ident, "result": result, "reason": reason}


def _cutoff(now: datetime, seconds: float) -> str:
    """``now`` minus the retention, in the ``ts`` form; a retention too long to subtract is the
    earliest time, so nothing is old enough."""
    try:
        return (now - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except OverflowError:
        return EARLIEST


def _prune_draft(
    store: Store,
    draft_id: str,
    cutoffs: dict[str, str],
    *,
    dry_run: bool,
    spawn: gate.AgentSpawn,
    ctx: Context,
    writer: log.LogWriter,
) -> Result | None:
    """One draft's result, or ``None`` when it needs no line (gone, or not expired after all)."""
    conn = store.conn
    try:
        entered = gate.enter(
            store,
            draft_id,
            gate.Request("prune"),
            spawn=spawn,
            opener=lambda: open_store(ctx.env),
            take_lease=not dry_run,
            on_event=log.lease_callback(writer),
        )
    except AgentLookupError:
        return _result("draft", draft_id, "skipped", "agent_unknown")
    except CliError as err:
        if err.code == "refused" and err.reason == "live":
            return _result("draft", draft_id, "skipped", "live")
        if err.code == "unavailable" and err.reason == "locked":
            return _result("draft", draft_id, "skipped", "locked")
        if err.code == "draft_not_found":
            return None  # deleted by someone else since the id read
        raise
    cutoff = cutoffs[_class(entered.row.status)]
    if not entered.row.updated_at < cutoff:
        manage.release(entered, conn)
        return None  # the draft was touched since the first read
    if dry_run:
        return _result("draft", draft_id, "would_delete")
    try:
        agent = gate.find_agent(entered.row, spawn)
        if agent is not None and agent.live:
            return _result("draft", draft_id, "skipped", "live")  # went live after the gate
        failed = False
        if agent is not None and agent.status != "torn_down":
            failed = not manage.teardown(spawn, agent.agent_id, draft_id, writer)
        applied = transitions.apply(
            conn,
            draft_id,
            "T19",
            check_lease=entered.check_lease,
            expect_status=entered.row.status,
            live=False,
            locked=False,
            cutoff=cutoff,
            teardown_failed=failed,
        )
    except AgentLookupError:
        return _result("draft", draft_id, "skipped", "agent_unknown")
    except transitions.Refused as exc:
        if exc.reason == "retained":
            return None
        return _result("draft", draft_id, "skipped", exc.reason)
    except (transitions.LostRace, transitions.NoSuchDraft):
        return None
    except StateError as exc:
        if isinstance(exc, lease.LeaseError) or exc.code == "unavailable":
            return _result("draft", draft_id, "skipped", "locked")  # contention, not a fault
        raise
    finally:
        manage.release(entered, conn)
    if applied.refusal == "teardown_failed":
        return _result("draft", draft_id, "skipped", "teardown_failed")
    return _result("draft", draft_id, "deleted")


def _class(status: str) -> str:
    return "open" if status in OPEN_STATUSES else "done"


def _ident(name: str) -> str:
    if re.fullmatch(ID_RE, name):
        return name
    return "x-" + hashlib.sha256(os.fsencode(name)).hexdigest()[:16]


def _sweep(root: Path, *, dry_run: bool) -> list[Result]:
    """Entries older than a day in the three directories; never follows a link."""
    results: list[Result] = []
    limit = time.time() - DAY_SECONDS
    for object_type, sub in SWEEPS:
        directory = root / sub
        try:
            if not stat.S_ISDIR(os.lstat(directory).st_mode):
                continue  # absent, or a symlink or file in its place: not ours to enter
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            path = directory / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if st.st_mtime >= limit:
                continue
            ident = _ident(name)
            if dry_run:
                results.append(_result(object_type, ident, "would_delete"))
                continue
            try:
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            except OSError:
                results.append(_result(object_type, ident, "skipped", "delete_failed"))
            else:
                results.append(_result(object_type, ident, "deleted"))
    return results


def _text(results: list[Result], dry_run: bool) -> str:
    lines = [
        f"{r['object_type']} {r['id']}: {r['result']}"
        + (f" ({r['reason']})" if r["reason"] else "")
        for r in results
    ]
    done = "would delete" if dry_run else "deleted"
    key = "would_delete" if dry_run else "deleted"
    count = sum(1 for r in results if r["result"] == key)
    skipped = sum(1 for r in results if r["result"] == "skipped")
    lines.append(f"{done} {count}, skipped {skipped}")
    return "\n".join(lines) + "\n"


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    started = time.monotonic()
    config = ctx.config()
    now = datetime.now(UTC)
    cutoffs = {
        "open": _cutoff(now, config.retention_open_s),
        "done": _cutoff(now, config.retention_done_s),
    }
    spawn = manage.make_spawn(ctx)
    results: list[Result] = []
    try:
        with manage.open_state(ctx) as store:
            writer = log.open_log(store.paths.root)
            rows = store.conn.execute(
                "SELECT draft_id, status, updated_at FROM drafts ORDER BY updated_at, draft_id"
            ).fetchall()
            try:
                with terminal.raise_on_signals():
                    for draft_id, status, updated_at in rows:
                        if not updated_at < cutoffs[_class(status)]:
                            continue
                        got = _prune_draft(
                            store,
                            draft_id,
                            cutoffs,
                            dry_run=args.dry_run,
                            spawn=spawn,
                            ctx=ctx,
                            writer=writer,
                        )
                        if got is not None:
                            results.append(got)
                    results.extend(_sweep(store.paths.root, dry_run=args.dry_run))
            except terminal.SignalExit as sig:  # the lease is released; log what was done so far
                manage.log_command(writer, "prune", sig.code, started, _counts(results))
                raise
            except (StateError, CliError) as exc:  # a fault, not contention: log what was done
                err = exc if isinstance(exc, CliError) else manage.cli_error(exc)
                manage.log_command(writer, "prune", err.exit_code, started, _counts(results))
                raise
            manage.log_command(writer, "prune", 0, started, _counts(results))
    except StateError as exc:
        raise manage.cli_error(exc) from None
    return Outcome(
        result={"dry_run": args.dry_run, "results": results, "warnings": []},
        text=_text(results, args.dry_run),
    )


_KINDS: Final = ("deleted", "would_delete", "skipped")


def _counts(results: list[Result]) -> dict[str, int]:
    return {r: sum(1 for x in results if x["result"] == r) for r in _KINDS}
