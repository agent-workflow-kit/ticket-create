"""``prune``: retention per class, skips, the agent teardown and the state directory sweep."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.manage_support import AGENT, World, did
from ticket_create import prune
from ticket_create.errors import CliError

OPEN = ("drafting", "ready", "failed", "abandoned")
DONE = ("created", "sprint_failed", "unknown")


def ago(days: float) -> str:
    when = datetime.now(UTC) - timedelta(days=days)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def results(doc: dict[str, Any], kind: str = "draft") -> list[tuple[str, str, str | None]]:
    return [(r["id"], r["result"], r["reason"]) for r in doc["results"] if r["object_type"] == kind]


def prune_run(w: World, *args: str) -> tuple[int, dict[str, Any], str]:
    return w.run("prune", *args, schema="cli/prune.json")


# --- retention -----------------------------------------------------------------------------


@pytest.mark.parametrize("status", OPEN)
def test_open_class_is_deleted_after_30_days_and_kept_before(world: World, status: str) -> None:
    world.listing([])
    old = world.draft(1, status, updated=ago(31))
    world.draft(2, status, updated=ago(29))
    code, doc, _ = prune_run(world)
    assert code == 0 and results(doc) == [(old, "deleted", None)]
    assert world.ids() == [did(2)]
    assert doc["dry_run"] is False and doc["warnings"] == []


@pytest.mark.parametrize("status", DONE)
def test_done_class_is_deleted_after_90_days_and_kept_before(world: World, status: str) -> None:
    world.listing([])
    old = world.draft(1, status, updated=ago(91))
    world.draft(2, status, updated=ago(60))
    code, doc, _ = prune_run(world)
    assert code == 0 and results(doc) == [(old, "deleted", None)]
    assert world.ids() == [did(2)]


def test_retention_is_measured_from_updated_at_not_created_at(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", created=ago(100), updated=ago(1))
    assert results(prune_run(world)[1]) == []
    assert world.ids() == [did(1)]


def test_retention_comes_from_the_config(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.listing([])
    d = world.draft(1, "failed", updated=ago(2))
    world.draft(2, "created", updated=ago(2))
    monkeypatch.setenv("TICKET_CREATE_RETENTION__OPEN", "1d")
    monkeypatch.setenv("TICKET_CREATE_RETENTION__DONE", "3d")
    assert results(prune_run(world)[1]) == [(d, "deleted", None)]


def test_deleting_removes_attempts_and_lease_rows(world: World) -> None:
    world.listing([])
    world.draft(1, "created", updated=ago(100))
    prune_run(world)
    for table in ("attempts", "lease", "drafts"):
        assert world.store.conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)  # noqa: S608


def test_dry_run_lists_without_deleting_or_leasing(world: World) -> None:
    world.listing([])
    d = world.draft(1, "failed", updated=ago(40))
    code, doc, _ = prune_run(world, "--dry-run")
    assert code == 0 and doc["dry_run"] is True
    assert results(doc) == [(d, "would_delete", None)]
    assert world.ids() == [d]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)
    assert not any(c[0] == "teardown" for c in world.spawn_calls())


def test_dry_run_still_reports_skips(world: World) -> None:
    d = world.draft(1, "failed", updated=ago(40), agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    assert results(prune_run(world, "--dry-run")[1]) == [(d, "skipped", "agent_unknown")]


# --- skips ---------------------------------------------------------------------------------


def test_a_held_lease_is_skipped_for_any_status_and_never_touched(world: World) -> None:
    world.listing([])
    ids = [world.draft(i, s, updated=ago(200)) for i, s in enumerate(("drafting", "unknown"), 1)]
    for d in ids:
        world.hold(d)
    code, doc, _ = prune_run(world)
    assert code == 0 and results(doc) == [(d, "skipped", "live") for d in ids]
    assert sorted(world.ids()) == sorted(ids)


def test_a_live_agent_is_skipped(world: World) -> None:
    d = world.draft(1, "failed", updated=ago(40), agent_id=AGENT)
    world.show_agent("live", d)
    assert results(prune_run(world)[1]) == [(d, "skipped", "live")]
    assert world.ids() == [d]


def test_a_failed_lookup_is_skipped_as_agent_unknown_and_never_fails(world: World) -> None:
    ok = world.draft(1, "failed", updated=ago(40))
    bad = world.draft(2, "failed", updated=ago(41), agent_id=AGENT)
    world.listing([])
    world.sc.add("agent-spawn", match=["show"], exit=1, stderr="boom", times=None)
    code, doc, err = prune_run(world)
    assert code == 0 and "boom" not in err
    assert sorted(results(doc)) == sorted(
        [(ok, "deleted", None), (bad, "skipped", "agent_unknown")]
    )
    assert world.ids() == [bad]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_a_lease_taken_between_the_reads_is_skipped_as_locked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = world.draft(1, "failed", updated=ago(40))

    def locked(*a: Any, **k: Any) -> Any:
        raise CliError("unavailable", "in use", reason="locked", draft_id=d)

    monkeypatch.setattr(prune.gate, "enter", locked)
    assert results(prune_run(world)[1]) == [(d, "skipped", "locked")]
    assert world.ids() == [d]


def test_other_gate_errors_are_not_swallowed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.draft(1, "failed", updated=ago(40))

    def broken(*a: Any, **k: Any) -> Any:
        raise CliError("lower_failed", "x", details={"tool": "ticketctl"})

    monkeypatch.setattr(prune.gate, "enter", broken)
    assert world.run("prune")[0] == 12


# --- the agent teardown --------------------------------------------------------------------


def test_the_parked_agent_is_torn_down_before_the_row_goes(world: World) -> None:
    d = world.draft(1, "failed", updated=ago(40), agent_id=AGENT)
    world.show_agent("parked", d)
    world.sc.add("agent-spawn", match=["teardown", AGENT], stdout="{}")
    assert results(prune_run(world)[1]) == [(d, "deleted", None)]
    assert any(c[:2] == ["teardown", AGENT] for c in world.spawn_calls())
    assert world.ids() == []


def test_a_failed_teardown_keeps_the_row_and_exits_0(world: World) -> None:
    d = world.draft(1, "failed", updated=ago(40), agent_id=AGENT)
    world.show_agent("parked", d)
    world.sc.add("agent-spawn", match=["teardown", AGENT], exit=1, stderr="detail")
    code, doc, err = prune_run(world)
    assert code == 0 and results(doc) == [(d, "skipped", "teardown_failed")]
    assert world.ids() == [d] and "detail" not in err
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


# --- the state directory sweep -------------------------------------------------------------


def age(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def test_old_entries_are_removed_and_fresh_ones_kept(world: World) -> None:
    root = world.store.paths.root
    for sub in ("prompts", "results", "tmp"):
        (root / sub).mkdir(exist_ok=True)
    old_prompt, new_prompt = root / "prompts" / "old1", root / "prompts" / "new1"
    old_result = root / "results" / "old2"
    old_dir = root / "tmp" / "dir1"
    for p in (old_prompt, new_prompt, old_result):
        p.write_text("x")
    old_dir.mkdir()
    (old_dir / "template.md").write_text("x")
    for p in (old_prompt, old_result, old_dir):
        age(p, 2)
    code, doc, _ = prune_run(world)
    assert code == 0
    assert results(doc, "prompt") == [("old1", "deleted", None)]
    assert results(doc, "result") == [("old2", "deleted", None)]
    assert results(doc, "tmp") == [("dir1", "deleted", None)]
    assert not old_prompt.exists() and not old_result.exists() and not old_dir.exists()
    assert new_prompt.exists()


def test_dry_run_keeps_old_entries(world: World) -> None:
    root = world.store.paths.root
    (root / "prompts").mkdir(exist_ok=True)
    p = root / "prompts" / "old1"
    p.write_text("x")
    age(p, 2)
    assert results(prune_run(world, "--dry-run")[1], "prompt") == [("old1", "would_delete", None)]
    assert p.exists()


def test_a_symlink_in_tmp_is_removed_itself_and_never_followed(
    world: World, tmp_path: Path
) -> None:
    root = world.store.paths.root
    (root / "tmp").mkdir(exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    link = root / "tmp" / "link1"
    link.symlink_to(outside)
    age(link, 5)
    age(outside, 5)
    code, doc, _ = prune_run(world)
    assert code == 0 and results(doc, "tmp") == [("link1", "deleted", None)]
    assert not link.is_symlink() and (outside / "precious").read_text() == "keep"


def test_a_symlink_inside_an_old_directory_is_not_followed(world: World, tmp_path: Path) -> None:
    root = world.store.paths.root
    (root / "tmp").mkdir(exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    d = root / "tmp" / "dir1"
    d.mkdir()
    (d / "inner").symlink_to(outside)
    age(d, 5)
    prune_run(world)
    assert not d.exists() and (outside / "precious").exists()


def test_the_sweep_does_not_enter_a_subdirectory_that_is_a_symlink(
    world: World, tmp_path: Path
) -> None:
    root = world.store.paths.root
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim"
    victim.write_text("keep")
    age(victim, 5)
    (root / "tmp").rmdir()
    (root / "tmp").symlink_to(outside)
    assert prune._sweep(root, dry_run=False) == [] and victim.exists()


def test_a_name_outside_the_id_grammar_gets_a_hashed_id(world: World) -> None:
    root = world.store.paths.root
    (root / "prompts").mkdir(exist_ok=True)
    odd = root / "prompts" / "we ird\x1b name"
    odd.write_text("x")
    age(odd, 3)
    code, doc, _ = prune_run(world)
    ((ident, result, _),) = results(doc, "prompt")
    assert code == 0 and result == "deleted" and ident.startswith("x-") and " " not in ident
    assert not odd.exists()


def test_missing_subdirectories_are_fine(world: World) -> None:
    code, doc, _ = prune_run(world)
    assert (code, doc["results"]) == (0, [])


def test_text_output_and_log_event_have_counts_and_no_text(world: World) -> None:
    world.listing([])
    world.draft(1, "failed", updated=ago(40), title="Secret title text")
    code, text, _ = world.run("prune")
    assert code == 0 and did(1) in text
    log_text = (world.store.paths.root / "log.jsonl").read_text()
    assert "Secret title text" not in log_text and '"command":"prune"' in log_text.replace(" ", "")


# --- review round 1 ------------------------------------------------------------------------


def test_an_agent_that_turned_live_after_the_gate_is_skipped_and_not_torn_down(
    world: World,
) -> None:
    d = world.draft(1, "failed", updated=ago(40), agent_id=AGENT)
    world.show_agent("parked", d, times=2)  # the gate's two lookups
    world.show_agent("live", d)  # the lookup under the lease
    world.sc.add("agent-spawn", match=["teardown"], times=None)
    code, doc, _ = prune_run(world)
    assert code == 0 and results(doc) == [(d, "skipped", "live")]
    assert not any(c[0] == "teardown" for c in world.spawn_calls())
    assert world.ids() == [d]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_a_lost_lease_is_skipped_as_locked(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from ticket_create import lease

    d = world.draft(1, "failed", updated=ago(40))
    world.listing([])

    def lost(*a: Any, **k: Any) -> Any:
        raise lease.LeaseLost("taken over")

    monkeypatch.setattr(prune.transitions, "apply", lost)
    assert results(prune_run(world)[1]) == [(d, "skipped", "locked")]


def test_other_state_errors_are_not_mapped_to_locked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.state import StateError

    world.draft(1, "failed", updated=ago(40))
    world.listing([])

    def broken(*a: Any, **k: Any) -> Any:
        raise StateError("internal", 1, "disk problem")

    monkeypatch.setattr(prune.transitions, "apply", broken)
    assert world.run("prune")[0] == 1


def test_a_state_error_still_logs_the_command_event_with_the_counts_so_far(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.state import StateError

    first = world.draft(1, "failed", updated=ago(41))
    world.draft(2, "failed", updated=ago(40))
    world.listing([])
    real = prune.transitions.apply
    calls: list[str] = []

    def second_breaks(*a: Any, **k: Any) -> Any:
        calls.append(a[1])
        if len(calls) > 1:
            raise StateError("internal", 1, "disk problem")
        return real(*a, **k)

    monkeypatch.setattr(prune.transitions, "apply", second_breaks)
    assert world.run("prune")[0] == 1
    assert world.ids() == [world.ids()[0]] and first not in world.ids()
    events = [
        json.loads(line) for line in (world.store.paths.root / "log.jsonl").read_text().splitlines()
    ]
    commands = [e for e in events if e.get("event") == "command"]
    assert len(commands) == 1
    assert commands[0]["command"] == "prune" and commands[0]["exit_code"] == 1
    assert commands[0]["counts"] == {"deleted": 1}
