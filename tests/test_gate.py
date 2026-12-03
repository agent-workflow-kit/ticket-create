"""The gate: the gate table, the live check, the agent lookup and the shared ``enter`` rule.

Every cell of the interface's Gate table has one case, the table in the interface is parsed
and compared with the code, and ``enter`` is driven against a real store and the fake
agent-spawn (by absolute path, with an explicit environment).
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts, gate, lease, transitions
from ticket_create.draft_ids import resolve_draft_id
from ticket_create.drafts import get_draft, update_draft
from ticket_create.errors import CliError
from ticket_create.lease import LeaseLost
from ticket_create.state import Store, open_store

from .support import Scenario, load_sample
from .test_lease import HOLDER_A, FakeClock, FakeProcesses
from .test_transitions import D0, D1, TOK_OTHER, build

ROOT = Path(__file__).parent.parent
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")

D2 = "0123456789abcdef0123456789abcdee"  # shares a long prefix with D0
AGENT = "ag-abcdefgh"
OTHER_AGENT = "ag-bcdefghi"
STATUSES = (
    "drafting",
    "ready",
    "failed",
    "abandoned",
    "unknown",
    "created",
    "sprint_failed",
    "links_failed",
)
LIVE_AGENT_STATUSES = ("launching", "live", "tearing_down")
SPAWN_TIMEOUT = 20.0


# --- the gate table --------------------------------------------------------------------------

Cell = tuple[str, str | None, str | None]  # (outcome, code, reason)

REFUSE_NOT_READY: Cell = ("refuse", "refused", "draft_not_ready")
REFUSE_CREATED: Cell = ("refuse", "refused", "already_created")
REFUSE_LIVE: Cell = ("refuse", "refused", "live")
REFUSE_COMBO: Cell = ("refuse", "usage", "invalid_combination")


def allow(plan: str) -> Cell:
    return ("allow", None, plan)


# Hand-written from the interface's table (one entry per cell); a drift test compares the
# refusals with the parsed document.
NR, CR, CB = REFUSE_NOT_READY, REFUSE_CREATED, REFUSE_COMBO
CONT, DISC = allow("continue"), allow("discard")
NEWGEN, SPRINT_ONLY = allow("new_generation"), allow("sprint_only")
FULL_SPRINT = allow("full_create_with_sprint")
_ROWS: dict[str, tuple[Cell, Cell, Cell, Cell, Cell]] = {
    "drafting": (NR, NR, NR, CONT, DISC),
    "ready": (allow("full_create"), CB, FULL_SPRINT, CONT, DISC),
    "failed": (NR, NR, NR, CONT, DISC),
    "abandoned": (NR, NR, NR, CONT, DISC),
    "unknown": (allow("full_create_same_key"), NEWGEN, FULL_SPRINT, NR, allow("discard_unknown")),
    "created": (CR, NEWGEN, SPRINT_ONLY, CR, DISC),
    "sprint_failed": (allow("sprint_only_stored"), NEWGEN, SPRINT_ONLY, CR, DISC),
    "links_failed": (allow("links_only_stored"), NEWGEN, SPRINT_ONLY, CR, DISC),
}
CELLS: dict[tuple[str, str], Cell] = {}
for _status, _row in _ROWS.items():
    for _col, _cell in zip(("create", "again", "sprint", "continue", "discard"), _row, strict=True):
        CELLS[(_status, _col)] = _cell


def request_for(column: str) -> gate.Request:
    return {
        "create": gate.Request("create"),
        "again": gate.Request("create", again=True),
        "sprint": gate.Request("create", sprint=True),
        "continue": gate.Request("continue"),
        "discard": gate.Request("discard"),
    }[column]


@pytest.mark.parametrize(("status", "column"), sorted(CELLS))
def test_gate_table_cell(status: str, column: str) -> None:
    outcome, code, detail = CELLS[(status, column)]
    decision = gate.gate(status, request_for(column))
    if outcome == "allow":
        assert (decision.allowed, decision.plan) == (True, detail)
        assert decision.error(D0) is None
    else:
        assert decision.allowed is False
        err = decision.error(D0)
        assert err is not None
        assert (err.code, err.reason, err.draft_id) == (code, detail, D0)


def test_every_cell_of_the_table_has_a_case() -> None:
    assert len(CELLS) == len(STATUSES) * 5


def _doc_rows() -> dict[str, list[str]]:
    section = INTERFACE.split("### Gate", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        if not line.startswith("| `") or "---" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        names = re.findall(r"`(\w+)`", cells[0])
        for name in names:
            rows[name] = cells[1:]
    return rows


def _doc_refusal(cell: str) -> tuple[str, str] | None:
    m = re.match(r"exit (\d+) `(\w+)`", cell)
    return (m.group(1), m.group(2)) if m else None


# The doc's phrase for an allowed cell -> the plan name the code uses for it. A phrase in
# _ANY_COLUMN_PLANS means the same in every column; a phrase whose plan is fixed by its column
# (continue, discard) is keyed by the phrase and the column and matches nothing else.
_ANY_COLUMN_PLANS: dict[str, str] = {
    "full create": "full_create",
    "full create with the same key": "full_create_same_key",
    "an override of the full create": "full_create_with_sprint",
    "new generation, full create": "new_generation",
    "sprint-only run": "sprint_only",
    "sprint-only run (the stored sprint)": "sprint_only_stored",
    "link-only run (the stored links)": "links_only_stored",
}
_COLUMN_PLANS: dict[tuple[str, str], str] = {
    ("allowed", "continue"): "continue",
    ("allowed", "discard"): "discard",
    ("allowed, its prompt says a ticket may exist", "discard"): "discard_unknown",
}


def _plan_for_phrase(
    cell: str,
    column: str,
    any_column: dict[str, str] = _ANY_COLUMN_PLANS,
    by_column: dict[tuple[str, str], str] = _COLUMN_PLANS,
) -> str | None:
    """The plan a documented phrase names in a column; None when the phrase is not valid there.

    A column-keyed phrase matches only its own column and an unkeyed one is a deliberate
    fallback; a phrase present in both tables is ambiguous and is an error, never a shadow.
    """
    keyed = by_column.get((cell, column))
    unkeyed = any_column.get(cell)
    assert keyed is None or unkeyed is None, f"phrase is both keyed and unkeyed: {cell!r}"
    return keyed if keyed is not None else unkeyed


def test_a_keyed_phrase_is_not_shadowed_by_an_unkeyed_one_or_taken_in_another_column() -> None:
    assert _plan_for_phrase("allowed", "continue") == "continue"
    assert _plan_for_phrase("allowed", "discard") == "discard"
    assert _plan_for_phrase("allowed", "create") is None
    assert _plan_for_phrase("allowed, its prompt says a ticket may exist", "continue") is None
    assert _plan_for_phrase("full create", "again") == "full_create"
    with pytest.raises(AssertionError):
        _plan_for_phrase("x", "continue", {"x": "a"}, {("x", "continue"): "b"})
    assert _plan_for_phrase("x", "discard", {}, {("x", "continue"): "b"}) is None


# Cells the doc marks as decided by the live check, not by the cell: (status, column) -> plan.
_LIVE_CELLS: dict[tuple[str, str], str] = {
    ("drafting", "continue"): "continue",  # allowed for an orphan, exit 20 live otherwise
    ("drafting", "discard"): "discard",  # exit 20 live while the draft is live
}
_DOC_COLUMNS = ("create", "again", "sprint", "continue", "discard")
_LIVE_CELL_PHRASES: dict[tuple[str, str], str] = {
    ("drafting", "continue"): (
        "allowed for an orphan (lease free and no live agent found), exit 20 `live` otherwise"
    ),
    ("drafting", "discard"): "exit 20 `live` while the draft is live (lease held or agent running)",
}


def test_the_code_agrees_with_the_interface_table() -> None:
    rows = _doc_rows()
    assert set(rows) == set(STATUSES)
    exit_of = {"refused": "20", "usage": "2"}
    for status, cells in rows.items():
        assert len(cells) == 5
        resolved: list[str] = []
        for cell in cells:
            resolved.append(resolved[-1] if cell == "same" else cell)
        for column, cell in zip(_DOC_COLUMNS, resolved, strict=True):
            outcome, code, detail = CELLS[(status, column)]
            where = (status, column, cell)
            if (status, column) in _LIVE_CELLS:
                assert cell == _LIVE_CELL_PHRASES[(status, column)], where
                assert (outcome, detail) == ("allow", _LIVE_CELLS[(status, column)]), where
                continue
            doc = _doc_refusal(cell)
            if doc is not None:
                assert doc[1] != "live", where  # only the cells above are decided by the live check
                assert outcome == "refuse", where
                assert code is not None
                assert (exit_of[code], detail) == doc, where
                continue
            plan = _plan_for_phrase(cell, column)
            assert plan is not None, f"unrecognised phrase in the Gate table: {where}"
            assert (outcome, detail) == ("allow", plan), where
            decision = gate.gate(status, request_for(column))
            assert (decision.allowed, decision.plan) == (True, plan), where


def test_prune_allows_every_status_and_retention_is_not_the_gates() -> None:
    for status in STATUSES:
        decision = gate.gate(status, gate.Request("prune"))
        assert decision.allowed is True
        assert decision.plan == "prune"


def test_gate_refuses_an_unknown_status_or_command() -> None:
    with pytest.raises(ValueError):
        gate.gate("orphan", gate.Request("create"))
    with pytest.raises(ValueError):
        gate.gate("ready", gate.Request("list"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gate.Request("discard", again=True)
    with pytest.raises(ValueError):
        gate.Request("continue", sprint=True)


# --- fixtures --------------------------------------------------------------------------------


@dataclass
class World:
    env: dict[str, str]
    store: Store
    other: Store  # a second connection: another process
    sc: Scenario
    spawn: gate.AgentSpawn
    events: list[tuple[str, str]]

    def opener(self) -> Store:
        return open_store(self.env)

    def draft(self, status: str, draft_id: str = D0, agent_id: str | None = None) -> None:
        build(self.store, status, draft_id)
        if agent_id is not None:
            update_draft(self.store.conn, draft_id, {"agent_id": agent_id})

    def enter(self, ref: str, request: gate.Request, **kw: Any) -> gate.Entered:
        kw.setdefault("on_event", lambda a, d: self.events.append((a, d)))
        return gate.enter(self.store, ref, request, spawn=self.spawn, opener=self.opener, **kw)

    def lease_rows(self) -> list[tuple[Any, ...]]:
        return self.store.conn.execute("SELECT draft_id, token FROM lease").fetchall()

    def spawn_calls(self) -> list[list[str]]:
        return [c["argv"] for c in self.sc.calls("agent-spawn")]

    def agent_json(
        self,
        status: str = "live",
        *,
        agent_id: str = AGENT,
        kind: str | None = "draft-ticket",
        draft: str = D0,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        agent = copy.deepcopy(load_sample("agent-spawn", "launch-done")["agent"])
        agent.update(
            agent_id=agent_id,
            status=status,
            kind=kind,
            labels=["owner=ticket-create", f"draft={draft}"] if labels is None else labels,
        )
        if status == "torn_down":
            agent["torn_down_at"] = "2026-11-03T10:00:00Z"
        return agent

    def show(self, status: str = "live", *, times: int | None = None, **kw: Any) -> None:
        agent_id = kw.get("agent_id", AGENT)
        doc = {
            "agent": self.agent_json(status, **kw),
            "runs": [],
            "session": None,
            "supervisor": None,
            "third_party_run": None,
            "repo_config_changed": None,
            "warnings": [],
        }
        self.sc.add(
            "agent-spawn",
            match=["show", agent_id],
            stdout_json=doc,
            schema="agent-spawn/cli/show.json",
            times=times,
        )

    def listing(self, agents: list[dict[str, Any]], *, times: int | None = None) -> None:
        self.sc.add(
            "agent-spawn",
            match=["list"],
            stdout_json={"agents": agents},
            schema="agent-spawn/cli/list.json",
            times=times,
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    store, other = open_store(env), open_store(env)
    sc = Scenario(tmp_path / "fake")
    spawn = gate.AgentSpawn(env=sc.env(), program=sc.program("agent-spawn"), timeout=SPAWN_TIMEOUT)
    yield World(env, store, other, sc, spawn, [])
    store.close()
    other.close()


@pytest.fixture(autouse=True)
def _fake_dir(tmp_path: Path) -> None:
    (tmp_path / "fake").mkdir()


def hold_lease(w: World, draft_id: str = D0) -> lease.Lease:
    """A lease held by a live process (this one) through the other connection."""
    return lease.acquire(w.other, draft_id, opener=w.opener)


def raises_cli(info: pytest.ExceptionInfo[CliError]) -> tuple[int, str, str | None]:
    return (info.value.exit_code, info.value.code, info.value.reason)


ENTER_COMMANDS = ("create", "continue", "discard", "prune")


# --- the live check runs before the lease ----------------------------------------------------


@pytest.mark.parametrize("command", ENTER_COMMANDS)
def test_a_live_drafting_draft_is_20_not_12_and_takes_no_lease(world: World, command: str) -> None:
    world.draft("drafting")
    held = hold_lease(world)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request(command))  # type: ignore[arg-type]
    expected = "draft_not_ready" if command == "create" else "live"
    assert raises_cli(info) == (20, "refused", expected)
    assert info.value.draft_id == D0
    assert world.lease_rows()[0][1] == held.token  # untouched
    assert world.events == []  # no lease event of ours
    assert world.spawn_calls() == []  # held lease or `create`: no agent lookup needed


@pytest.mark.parametrize("command", ("continue", "discard", "prune"))
@pytest.mark.parametrize("status", ("ready", "failed", "abandoned"))
def test_a_held_lease_makes_every_status_live_for_continue_discard_and_prune(
    world: World, command: str, status: str
) -> None:
    world.draft(status)
    hold_lease(world)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request(command))  # type: ignore[arg-type]
    assert raises_cli(info) == (20, "refused", "live")


def test_a_held_lease_on_a_ready_draft_is_locked_for_create(world: World) -> None:
    world.draft("ready")
    hold_lease(world)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"))
    assert raises_cli(info) == (12, "unavailable", "locked")
    assert info.value.retryable is True


@pytest.mark.parametrize("command", ("continue", "discard", "prune"))
@pytest.mark.parametrize("agent_status", LIVE_AGENT_STATUSES)
@pytest.mark.parametrize("status", ("ready", "failed", "abandoned"))
def test_a_live_agent_is_exit_20_live_for_every_status(
    world: World, command: str, agent_status: str, status: str
) -> None:
    world.draft(status, agent_id=AGENT)
    world.show(agent_status, times=None)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request(command))  # type: ignore[arg-type]
    assert raises_cli(info) == (20, "refused", "live")
    assert world.lease_rows() == []  # refused before any lease
    assert world.events == []


@pytest.mark.parametrize("agent_status", ("parked", "torn_down"))
@pytest.mark.parametrize("command", ("continue", "discard", "prune"))
def test_a_parked_or_torn_down_agent_is_not_live(
    world: World, command: str, agent_status: str
) -> None:
    world.draft("failed", agent_id=AGENT)
    world.show(agent_status, times=None)
    entered = world.enter(D0, gate.Request(command))  # type: ignore[arg-type]
    assert entered.row.draft_id == D0
    assert entered.lease is not None
    assert [r[0] for r in world.lease_rows()] == [D0]
    entered.release(world.store.conn)
    assert world.lease_rows() == []


def test_an_orphan_drafting_draft_may_be_continued(world: World) -> None:
    world.draft("drafting")
    world.listing([], times=None)
    entered = world.enter(D0, gate.Request("continue"))
    assert entered.decision.plan == "continue"
    assert entered.row.status == "drafting"
    entered.release(world.store.conn)


def test_create_makes_no_agent_lookup_even_when_an_agent_is_live(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.show("live", times=None)
    entered = world.enter(D0, gate.Request("create"))
    assert entered.decision.plan == "full_create"
    assert world.spawn_calls() == []
    entered.release(world.store.conn)


def test_a_gate_cell_refusal_comes_before_the_lease_and_after_the_live_check(
    world: World,
) -> None:
    world.draft("created", agent_id=AGENT)
    world.show("live", times=None)
    with pytest.raises(CliError) as info:  # live wins over already_created
        world.enter(D0, gate.Request("continue"))
    assert raises_cli(info) == (20, "refused", "live")


@pytest.mark.parametrize("status", ("unknown", "created", "sprint_failed"))
def test_a_cell_refusal_takes_no_lease(world: World, status: str) -> None:
    world.draft(status)
    world.listing([], times=None)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("continue"))
    assert info.value.exit_code == 20
    assert world.lease_rows() == []
    assert world.events == []


# --- the lookup: stored id first, then labels ------------------------------------------------


def test_a_stored_id_is_looked_up_with_show_and_never_with_list(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.show("parked")
    world.enter(D0, gate.Request("discard")).release(world.store.conn)
    assert [c[0] for c in world.spawn_calls()] == ["show", "show"]  # before and under the lease
    assert world.spawn_calls()[0] == ["show", AGENT, "--json"]


def test_a_stored_id_whose_show_exits_10_is_no_agent(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show", AGENT], exit=10, stdout='{"error": {}}', times=None)
    entered = world.enter(D0, gate.Request("discard"))
    assert {c[0] for c in world.spawn_calls()} == {"show"}  # and no fallback to the labels
    entered.release(world.store.conn)


def test_without_a_stored_id_the_labels_decide(world: World) -> None:
    world.draft("failed")
    world.listing([world.agent_json("live")], times=None)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("discard"))
    assert raises_cli(info) == (20, "refused", "live")
    assert world.spawn_calls()[0] == [
        "list",
        "--label",
        "owner=ticket-create",
        "--label",
        f"draft={D0}",
        "--json",
    ]


def test_an_empty_label_lookup_is_no_agent(world: World) -> None:
    world.draft("failed")
    world.listing([])
    world.enter(D0, gate.Request("discard")).release(world.store.conn)


def test_torn_down_other_kind_and_foreign_label_hits_are_not_candidates(world: World) -> None:
    world.draft("failed")
    world.listing(
        [
            world.agent_json("torn_down", agent_id="ag-aaaaaaaa"),
            world.agent_json("live", agent_id="ag-bbbbbbbb", kind="implement"),
            world.agent_json("live", agent_id="ag-cccccccc", kind=None),
            world.agent_json("live", agent_id="ag-dddddddd", draft=D1),
            world.agent_json("live", agent_id="ag-eeeeeeee", labels=[]),
            world.agent_json("parked", agent_id="ag-ffffffff"),
        ]
    )
    world.enter(D0, gate.Request("discard")).release(world.store.conn)


def test_two_label_hits_are_a_lookup_error_never_no_agent(world: World) -> None:
    world.draft("failed")
    world.listing([world.agent_json("parked", agent_id="ag-aaaaaaaa"), world.agent_json("parked")])
    with pytest.raises(gate.AgentLookupError) as info:
        world.enter(D0, gate.Request("discard"))
    assert raises_cli(info) == (12, "lower_failed", None)  # type: ignore[arg-type]
    assert info.value.details == {"tool": "agent-spawn"}
    assert world.lease_rows() == []


def _lookup_failures() -> list[tuple[str, dict[str, Any]]]:
    return [
        ("exit_12", {"exit": 12, "stdout": '{"error": {"code": "unavailable"}}'}),
        ("exit_1", {"exit": 1}),
        ("exit_2", {"exit": 2, "stderr": "usage"}),
        ("not_json", {"exit": 0, "stdout": "not json"}),
        ("empty", {"exit": 0, "stdout": ""}),
        ("array", {"exit": 0, "stdout": "[]"}),
        ("duplicate_key", {"exit": 0, "stdout": '{"agent": {}, "agent": {}}'}),
        ("missing_member", {"exit": 0, "stdout": "{}"}),
        ("agent_not_object", {"exit": 0, "stdout": '{"agent": 1}'}),
        ("agents_not_list", {"exit": 0, "stdout": '{"agents": 1}'}),
    ]


@pytest.mark.parametrize("command", ("continue", "discard", "prune"))
@pytest.mark.parametrize(("name", "entry"), _lookup_failures())
@pytest.mark.parametrize("stored", (True, False))
def test_any_lookup_failure_raises_lower_failed_before_anything_changes(
    world: World, command: str, name: str, entry: dict[str, Any], stored: bool
) -> None:
    world.draft("ready", agent_id=AGENT if stored else None)
    world.sc.add("agent-spawn", match=["show" if stored else "list"], times=None, **entry)
    before = get_draft(world.store.conn, D0)
    with pytest.raises(gate.AgentLookupError) as info:
        world.enter(D0, gate.Request(command))  # type: ignore[arg-type]
    err = info.value
    assert (err.exit_code, err.code, err.details, err.draft_id) == (
        12,
        "lower_failed",
        {"tool": "agent-spawn"},
        D0,
    )
    assert isinstance(err, CliError)
    assert world.lease_rows() == []
    assert get_draft(world.store.conn, D0) == before


def test_an_unknown_agent_status_is_a_lookup_error(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    doc = {"agent": world.agent_json("live") | {"status": "hibernating"}}
    world.sc.add("agent-spawn", match=["show"], stdout=json.dumps(doc), times=None)
    with pytest.raises(gate.AgentLookupError):
        world.enter(D0, gate.Request("discard"))


def test_a_show_that_names_another_agent_is_a_lookup_error(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    doc = {"agent": world.agent_json("parked", agent_id=OTHER_AGENT)}
    world.sc.add("agent-spawn", match=["show"], stdout=json.dumps(doc), times=None)
    with pytest.raises(gate.AgentLookupError):
        world.enter(D0, gate.Request("discard"))


def test_a_timeout_is_a_lookup_error(tmp_path: Path, world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], delay=3.0, stdout='{"agent": {}}', times=None)
    quick = gate.AgentSpawn(
        env=world.sc.env(), program=world.sc.program("agent-spawn"), timeout=0.3
    )
    with pytest.raises(gate.AgentLookupError):
        gate.enter(world.store, D0, gate.Request("discard"), spawn=quick, opener=world.opener)
    assert world.lease_rows() == []


def test_a_missing_agent_spawn_is_a_lookup_error(tmp_path: Path, world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    missing = gate.AgentSpawn(env={"PATH": ""}, program="agent-spawn", timeout=2.0)
    with pytest.raises(gate.AgentLookupError) as info:
        gate.enter(world.store, D0, gate.Request("discard"), spawn=missing, opener=world.opener)
    assert (info.value.exit_code, info.value.code) == (12, "lower_failed")
    assert info.value.details == {"tool": "agent-spawn"}
    assert "not found" in info.value.message
    assert "did not run" not in info.value.message


def test_a_timeout_message_says_it_did_not_run_to_the_end(tmp_path: Path, world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], delay=3.0, stdout='{"agent": {}}', times=None)
    quick = gate.AgentSpawn(
        env=world.sc.env(), program=world.sc.program("agent-spawn"), timeout=0.3
    )
    with pytest.raises(gate.AgentLookupError) as info:
        gate.enter(world.store, D0, gate.Request("discard"), spawn=quick, opener=world.opener)
    assert "did not run to the end" in info.value.message
    assert "not found" not in info.value.message


def test_create_survives_a_broken_agent_spawn(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    broken = gate.AgentSpawn(env={"PATH": ""}, program="agent-spawn", timeout=2.0)
    entered = gate.enter(world.store, D0, gate.Request("create"), spawn=broken, opener=world.opener)
    entered.release(world.store.conn)


@pytest.mark.parametrize(
    "bad", ["--help", "-x", "ag-ABCDEFGH", "ag-abcdefg", "ag-abcdefgh ", "../x"]
)
def test_a_stored_agent_id_outside_the_grammar_never_reaches_argv(world: World, bad: str) -> None:
    world.draft("ready")
    try:  # the store's own grammar check may refuse it first; bypass it as a damaged db would
        world.store.conn.execute("UPDATE drafts SET agent_id = ? WHERE draft_id = ?", (bad, D0))
    except sqlite3.Error:
        pytest.skip("the database itself refuses this value")
    world.sc.add("agent-spawn", match=[], stdout="{}", times=None)
    with pytest.raises(CliError):
        world.enter(D0, gate.Request("discard"))
    assert world.spawn_calls() == []


def test_the_child_environment_is_exactly_the_one_given(world: World) -> None:
    world.draft("ready", agent_id=AGENT)
    world.show("parked")
    world.enter(D0, gate.Request("discard")).release(world.store.conn)
    assert set(world.spawn.env) == {"TC_FAKE_SCENARIO", "TC_FAKE_PYTHON", "PATH"}


# --- draft references ------------------------------------------------------------------------


def test_a_prefix_resolves_through_the_known_ids(world: World) -> None:
    world.draft("ready", D1)
    world.draft("ready", D0)
    entered = world.enter(D0[:8], gate.Request("create"))
    assert entered.row.draft_id == D0
    entered.release(world.store.conn)


def test_an_ambiguous_prefix_is_exit_21_with_sorted_candidates(world: World) -> None:
    world.draft("ready", D0)
    world.draft("ready", D2)
    with pytest.raises(CliError) as info:
        world.enter(D0[:12], gate.Request("create"))
    assert raises_cli(info) == (21, "ambiguous_draft", None)
    assert info.value.details["candidates"] == sorted([D0, D2])
    assert world.lease_rows() == []


def test_an_unknown_draft_is_exit_10(world: World) -> None:
    world.draft("ready", D0)
    with pytest.raises(CliError) as info:
        world.enter(D1[:8], gate.Request("create"))
    assert raises_cli(info) == (10, "draft_not_found", None)


def test_a_percent_or_underscore_is_no_wildcard(world: World) -> None:
    world.draft("ready", D0)
    for ref in ("%", "012345%", "_12345", "0123_5"):
        with pytest.raises(CliError) as info:
            world.enter(ref, gate.Request("create"))
        assert info.value.exit_code == 10


def test_resolution_uses_the_stored_ids(world: World) -> None:
    world.draft("ready", D0)
    assert resolve_draft_id(D0[:6], drafts.draft_ids(world.store.conn)) == D0


# --- enter: the lease and the re-read under it -----------------------------------------------


def test_enter_returns_the_row_under_a_held_lease(world: World) -> None:
    world.draft("ready")
    entered = world.enter(D0, gate.Request("create"))
    assert isinstance(entered.lease, lease.Lease)
    assert entered.row == get_draft(world.store.conn, D0)
    assert lease.is_held(world.other.conn, D0) is True
    assert [e for e in world.events if e[1] == D0][0][0] == "acquired"
    entered.release(world.store.conn)
    assert lease.is_held(world.other.conn, D0) is False


def test_a_dry_run_takes_no_lease(world: World) -> None:
    world.draft("ready")
    entered = world.enter(D0, gate.Request("create"), take_lease=False)
    assert entered.lease is None
    assert world.lease_rows() == []
    entered.release(world.store.conn)  # a no-op


def test_a_dry_run_is_still_refused_when_live(world: World) -> None:
    world.draft("drafting")
    hold_lease(world)
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"), take_lease=False)
    assert info.value.reason == "draft_not_ready"


def test_a_status_change_between_the_first_read_and_the_lease_is_caught(world: World) -> None:
    world.draft("ready")

    def change() -> None:
        update_draft(world.other.conn, D0, {"status": "drafting"})

    done: list[bool] = []

    def on_event(action: str, draft_id: str) -> None:
        if action == "acquired" and not done:
            done.append(True)
            change()

    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"), on_event=on_event)
    assert raises_cli(info) == (20, "refused", "draft_not_ready")
    assert world.lease_rows() == []  # the lease was released


def test_a_cell_change_between_the_reads_is_caught(world: World) -> None:
    world.draft("ready")
    done: list[bool] = []

    def on_event(action: str, draft_id: str) -> None:
        if action == "acquired" and not done:
            done.append(True)
            update_draft(world.other.conn, D0, {"status": "failed"})

    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"), on_event=on_event)
    assert raises_cli(info) == (20, "refused", "draft_not_ready")
    assert world.lease_rows() == []


def test_an_agent_that_appears_between_the_reads_is_caught(world: World) -> None:
    world.draft("failed")
    world.listing([], times=1)  # the first lookup: no agent
    world.listing([world.agent_json("live")], times=1)  # the second one, under the lease
    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("continue"))
    assert raises_cli(info) == (20, "refused", "live")
    assert len(world.spawn_calls()) == 2
    assert world.lease_rows() == []


def test_our_own_lease_does_not_make_the_draft_live(world: World) -> None:
    world.draft("drafting")
    world.listing([], times=None)
    entered = world.enter(D0, gate.Request("continue"))  # the re-read must ignore our own lease
    assert entered.lease is not None
    entered.release(world.store.conn)


def test_a_draft_deleted_between_the_reads_is_exit_10_and_releases_the_lease(
    world: World,
) -> None:
    world.draft("ready")

    def on_event(action: str, draft_id: str) -> None:
        if action == "acquired":
            drafts.delete_draft(world.other.conn, D0)

    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"), on_event=on_event)
    assert raises_cli(info) == (10, "draft_not_found", None)
    assert world.lease_rows() == []


def test_a_gate_cell_refusal_under_the_lease_releases_it(world: World) -> None:
    world.draft("ready")
    world.listing([], times=None)

    def on_event(action: str, draft_id: str) -> None:
        if action == "acquired":
            update_draft(world.other.conn, D0, {"status": "failed"})

    with pytest.raises(CliError) as info:
        world.enter(D0, gate.Request("create"), on_event=on_event)
    assert raises_cli(info) == (20, "refused", "draft_not_ready")
    assert world.lease_rows() == []


# --- the lease seam for the transitions ------------------------------------------------------


def test_the_check_lease_closure_lets_the_holder_write(world: World) -> None:
    world.draft("failed")
    world.listing([], times=None)
    entered = world.enter(D0, gate.Request("continue"))
    result = transitions.apply(
        world.store.conn, D0, "T3", check_lease=entered.check_lease, run_token="b0" * 16
    )
    assert result.draft is not None and result.draft.status == "drafting"
    entered.release(world.store.conn)


def test_the_check_lease_closure_refuses_after_a_takeover_and_changes_nothing(
    tmp_path: Path,
) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg2"), "HOME": str(tmp_path / "home")}
    clock, procs = FakeClock(), FakeProcesses({HOLDER_A[0]: HOLDER_A[1], 5: "boot:5"})
    a, b = open_store(env), open_store(env)
    try:
        build(a, "failed")
        sc = Scenario(tmp_path / "fake2") if (tmp_path / "fake2").mkdir() is None else None
        assert sc is not None
        sc.add("agent-spawn", match=["list"], stdout_json={"agents": []},
               schema="agent-spawn/cli/list.json", times=None)  # fmt: skip
        spawn = gate.AgentSpawn(env=sc.env(), program=sc.program("agent-spawn"), timeout=20.0)
        entered = gate.enter(
            a, D0, gate.Request("continue"), spawn=spawn, opener=lambda: open_store(env),
            clock=clock, processes=procs, holder=lease.Holder(*HOLDER_A),
        )  # fmt: skip
        procs.table[HOLDER_A[0]] = None  # the holder "dies"; another process takes over
        lease.acquire(b, D0, opener=lambda: open_store(env), clock=clock, processes=procs,
                      holder=lease.Holder(5, "boot:5"))  # fmt: skip
        before = get_draft(a.conn, D0)
        with pytest.raises(LeaseLost):
            transitions.apply(
                a.conn, D0, "T3", check_lease=entered.check_lease, run_token="b0" * 16
            )
        assert get_draft(a.conn, D0) == before
    finally:
        a.close()
        b.close()


def test_a_dry_run_entered_has_the_explicit_no_lease_check(world: World) -> None:
    world.draft("ready")
    entered = world.enter(D0, gate.Request("create"), take_lease=False)
    assert entered.check_lease is transitions.NO_LEASE


# --- lease.is_held and Lease.check_token -----------------------------------------------------


def test_is_held_follows_the_takeover_rule_of_acquire(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg3"), "HOME": str(tmp_path / "home")}
    clock = FakeClock()
    procs = FakeProcesses({HOLDER_A[0]: HOLDER_A[1]})
    a = open_store(env)
    try:
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is False  # no row
        held = lease.acquire(a, "d1", opener=lambda: open_store(env), clock=clock,
                             processes=procs, holder=lease.Holder(*HOLDER_A))  # fmt: skip
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is True
        clock.advance(lease.TTL_SECONDS + 1)  # expired but within one more TTL: still held
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is True
        clock.advance(lease.TTL_SECONDS + 1)  # expired by more than one TTL: takeable
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is False
        held.renew(a.conn)
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is True
        procs.table[HOLDER_A[0]] = None  # the holder died
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is False
        procs.table[HOLDER_A[0]] = "boot:other"  # a reused pid
        assert lease.is_held(a.conn, "d1", clock=clock, processes=procs) is False
    finally:
        a.close()


def test_is_held_is_read_only(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg4"), "HOME": str(tmp_path / "home")}
    a = open_store(env)
    try:
        a.conn.execute(
            "INSERT INTO lease (draft_id, pid, start_time, token, expires_at) "
            "VALUES ('d1', 1, 's', 'a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1', 1.0)"
        )
        before = a.conn.execute("SELECT * FROM lease").fetchall()
        lease.is_held(a.conn, "d1")
        assert a.conn.execute("SELECT * FROM lease").fetchall() == before
        assert not a.conn.in_transaction
    finally:
        a.close()


# --- lease rows of deleted drafts are removed with the draft ---------------------------------


def _stale_lease(store: Store, draft_id: str) -> None:
    store.conn.execute(
        "INSERT INTO lease (draft_id, pid, start_time, token, expires_at) "
        "VALUES (?, 4000009, 'gone', ?, 1.0)",
        (draft_id, TOK_OTHER),
    )


def test_t18_deletes_the_lease_row_with_the_draft(world: World) -> None:
    world.draft("ready")
    _stale_lease(world.store, D0)
    transitions.apply(world.store.conn, D0, "T18", check_lease=transitions.NO_LEASE, live=False)
    assert world.lease_rows() == []


def test_t19_deletes_the_lease_row_of_a_crashed_holder_with_the_draft(world: World) -> None:
    world.draft("ready")
    _stale_lease(world.store, D0)
    transitions.apply(
        world.store.conn, D0, "T19", check_lease=transitions.NO_LEASE,
        live=False, locked=False, cutoff="9999-01-01T00:00:00.000000Z",
    )  # fmt: skip
    assert world.lease_rows() == []


def test_t2_deletes_the_lease_row_with_the_new_draft(world: World) -> None:
    world.draft("drafting")
    _stale_lease(world.store, D0)
    row = get_draft(world.store.conn, D0)
    assert row is not None and row.run_token is not None
    transitions.apply(
        world.store.conn, D0, "T2", check_lease=transitions.NO_LEASE, run_token=row.run_token
    )
    assert world.lease_rows() == []


def test_a_kept_row_keeps_its_lease_row(world: World) -> None:
    world.draft("ready")
    _stale_lease(world.store, D0)
    result = transitions.apply(
        world.store.conn, D0, "T18", check_lease=transitions.NO_LEASE,
        live=False, teardown_failed=True,
    )  # fmt: skip
    assert result.refusal == "teardown_failed"
    assert len(world.lease_rows()) == 1


def test_other_drafts_lease_rows_stay(world: World) -> None:
    world.draft("ready", D0)
    world.draft("ready", D1)
    _stale_lease(world.store, D1)
    transitions.apply(world.store.conn, D0, "T18", check_lease=transitions.NO_LEASE, live=False)
    assert [r[0] for r in world.lease_rows()] == [D1]


# --- `create --link L` (D-38) -------------------------------------------------------------------

LINK_PLANS = {
    "ready": "full_create_with_sprint",  # an override of the full create (the --sprint cell)
    "unknown": "full_create_with_sprint",
    "created": "links_only",
    "sprint_failed": "sprint_only_stored",  # the sprint-only run first; it goes on to the links
    "links_failed": "links_only",
}


@pytest.mark.parametrize(("status", "plan"), sorted(LINK_PLANS.items()))
def test_a_link_flag_takes_the_sprint_cell_but_is_a_link_only_run_once_a_ticket_exists(
    status: str, plan: str
) -> None:
    decision = gate.gate(status, gate.Request("create", link=True))
    assert (decision.allowed, decision.plan) == (True, plan)


@pytest.mark.parametrize("status", ["drafting", "failed", "abandoned"])
def test_a_link_flag_on_a_draft_without_an_artifact_is_not_ready(status: str) -> None:
    decision = gate.gate(status, gate.Request("create", link=True))
    assert not decision.allowed and decision.reason == "draft_not_ready"


def test_again_and_sprint_win_over_a_link_flag() -> None:
    again = gate.gate("links_failed", gate.Request("create", again=True, link=True))
    assert again.plan == "new_generation"
    sprint = gate.gate("links_failed", gate.Request("create", sprint=True, link=True))
    assert sprint.plan == "sprint_only"
    with pytest.raises(ValueError):
        gate.Request("continue", link=True)
