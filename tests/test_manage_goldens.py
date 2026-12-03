"""Goldens of ``list``, ``show``, ``discard`` and ``prune``: the documents the commands print."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests import golden
from tests.manage_support import AGENT, GOLDEN_CASES, World, did

STAMP = "2026-01-0{}T03:04:05.000000Z"


def old() -> str:
    return (datetime.now(UTC) - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def render(w: World, command: str, case: str) -> dict[str, Any]:
    schema = f"cli/{command}.json"
    run = w.run
    w.listing([])
    if (command, case) == ("list", "empty"):
        return run("list", schema=schema)[1]
    if (command, case) == ("list", "links-failed"):
        w.draft(
            1, "links_failed", created=STAMP.format(1), updated=STAMP.format(1), title="A title"
        )
        return run("list", "--all", schema=schema)[1]
    if (command, case) == ("list", "rows"):
        w.draft(1, "ready", created=STAMP.format(1), updated=STAMP.format(1), title="Ready one")
        w.draft(2, "drafting", created=STAMP.format(2), updated=STAMP.format(2))
        held = w.draft(3, "drafting", created=STAMP.format(3), updated=STAMP.format(3))
        w.hold(held)
        w.draft(4, "failed", created=STAMP.format(4), updated=STAMP.format(4), agent_id=AGENT)
        w.show_agent("parked", did(4))
        w.draft(5, "created", created=STAMP.format(5), updated=STAMP.format(5), title="Done")
        return run("list", "--all", schema=schema)[1]
    if command == "show":
        status = {"failed": "failed", "links-failed": "links_failed"}.get(case, "ready")
        d = w.draft(1, status, created=STAMP.format(1), updated=STAMP.format(1), title="A title")
        extra = ("--body",) if case == "with-body" else ()
        doc = run("show", d, *extra, schema=schema)[1]
        for attempt in doc["draft"]["attempts"]:  # a random id: fixed for the golden file
            attempt["attempt_id"] = "A" * 22
        return doc
    if command == "discard":
        if case == "discarded":
            d = w.draft(1, "failed", agent_id=AGENT)
            w.show_agent("parked", d)
            w.teardown()
            return run("discard", d, "--yes", schema=schema)[1]
        if case == "refused":
            held, free = w.draft(1), w.draft(2)
            w.hold(held)
            return run("discard", held, free, "--yes", schema=schema)[1]
        d = w.draft(1, "failed", agent_id=AGENT)
        w.show_agent("parked", d)
        w.sc.add("agent-spawn", match=["teardown", AGENT], exit=1)
        return run("discard", d, "--yes", schema=schema)[1]
    if case == "deleted":
        w.draft(1, "created", updated=old())
        w.draft(2, "failed", updated=old())
        return run("prune", schema=schema)[1]
    if case == "dry-run":
        w.draft(1, "failed", updated=old())
        return run("prune", "--dry-run", schema=schema)[1]
    held = w.draft(1, "ready", updated=old())
    w.hold(held)
    w.draft(2, "failed", updated=old(), agent_id=AGENT)
    w.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    return run("prune", schema=schema)[1]


CASES = [(c, case) for c, cases in GOLDEN_CASES.items() for case in cases]


@pytest.mark.parametrize(("command", "case"), CASES)
def test_manage_goldens(world: World, command: str, case: str) -> None:
    golden.assert_golden("cli", command, case, render(world, command, case))
