"""The per-draft lease: contention, renewal, takeover, suspend and the token check."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ticket_create import drafts, gateway, lease
from ticket_create.lease import (
    RENEW_INTERVAL_SECONDS,
    TTL_SECONDS,
    LeaseHeld,
    LeaseLost,
    acquire,
)
from ticket_create.state import MIGRATIONS, StateError, Store, ensure_state_dir, open_store

V1_FIXTURE = Path(__file__).parent / "fixtures" / "state-v1.sql"
V3_FIXTURE = Path(__file__).parent / "fixtures" / "state-v3.sql"
T0_WALL = 1_800_000_000.0


class FakeClock:
    """Two clocks that move on their own: a suspend moves the wall clock only."""

    def __init__(self) -> None:
        self.mono = 1000.0
        self.wall = T0_WALL

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds

    def suspend(self, seconds: float) -> None:
        self.wall += seconds


class FakeProcesses:
    """A process table: pid -> start identity, None (no such process) or '' (unknown)."""

    def __init__(self, table: dict[int, str | None] | None = None) -> None:
        self.table = dict(table or {})

    def start_time(self, pid: int) -> str | None:
        return self.table.get(pid)


HOLDER_A = (4_000_001, "boot:100")
HOLDER_B = (4_000_002, "boot:200")


def env_for(tmp_path: Path) -> dict[str, str]:
    return {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "xdg-state")}


class Setup:
    def __init__(self, tmp_path: Path) -> None:
        self.env = env_for(tmp_path)
        self.clock = FakeClock()
        self.procs = FakeProcesses({HOLDER_A[0]: HOLDER_A[1], HOLDER_B[0]: HOLDER_B[1]})
        self.events: list[tuple[str, str]] = []
        self.stores: list[Store] = []

    def store(self) -> Store:
        s = open_store(self.env)
        self.stores.append(s)
        return s

    def opener(self) -> Store:
        return open_store(self.env)

    def acquire(
        self,
        store: Store,
        draft_id: str = "d1",
        holder: tuple[int, str] = HOLDER_A,
        **kw: object,
    ) -> lease.Lease:
        on_event = kw.pop("on_event", None) or (
            lambda action, did: self.events.append((action, did))
        )
        return acquire(
            store,
            draft_id,
            opener=self.opener,
            clock=self.clock,
            processes=self.procs,
            holder=lease.Holder(*holder),
            on_event=on_event,  # type: ignore[arg-type]
            **kw,  # type: ignore[arg-type]
        )


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    s = Setup(tmp_path)
    yield s
    for store in s.stores:
        store.close()


def row(store: Store, draft_id: str = "d1") -> tuple[Any, ...]:
    """The lease row, or an empty tuple."""
    return (
        store.conn.execute(
            "SELECT pid, start_time, token, expires_at FROM lease WHERE draft_id = ?", (draft_id,)
        ).fetchone()
        or ()
    )


def insert_draft(conn: sqlite3.Connection, draft_id: str) -> None:
    conn.execute(
        "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project) "
        "VALUES (?, 'ready', 'headless', 't', 't', 's', 'p')",
        (draft_id,),
    )


# --- schema -----------------------------------------------------------------------


def test_lease_table_is_part_of_the_migrations(setup: Setup) -> None:
    store = setup.store()
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(lease)")]
    assert cols == ["draft_id", "pid", "start_time", "token", "expires_at"]
    assert store.version == len(MIGRATIONS)


def test_token_must_be_32_lowercase_hex_and_draft_id_not_empty(setup: Setup) -> None:
    store = setup.store()
    for bad_id, token in [("", "a" * 32), ("d1", "A" * 32), ("d1", "a" * 31), ("d1", "g" * 32)]:
        with pytest.raises(sqlite3.IntegrityError):
            store.conn.execute(
                "INSERT INTO lease (draft_id, pid, start_time, token, expires_at) "
                "VALUES (?, 1, 's', ?, 0)",
                (bad_id, token),
            )


def normalized_schema(path: Path) -> dict[str, str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")
        return {f"{t}:{n}": "".join(sql.split()).lower() for t, n, sql in rows}
    finally:
        conn.close()


def test_frozen_v3_fixture_has_the_same_schema_as_the_migrations_and_opens(
    tmp_path: Path,
) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.executescript(V3_FIXTURE.read_text())
    conn.close()
    fixture_schema = normalized_schema(paths.db)
    fresh_env = env_for(tmp_path / "fresh")
    with open_store(fresh_env, migrations=MIGRATIONS[:3]) as fresh:  # the schema of version 3
        fresh_schema = normalized_schema(fresh.paths.db)
    assert fixture_schema == fresh_schema
    assert "table:lease" in fresh_schema
    with open_store(env) as store:  # and a version 3 database opens, migrating to the latest
        assert store.version == len(MIGRATIONS) == 4
        rows = store.conn.execute("SELECT draft_id, pid FROM lease").fetchall()
        assert rows == [("old-1", 4242)]


def test_a_v1_database_with_rows_is_upgraded_through_migrations_2_and_3(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.executescript(V1_FIXTURE.read_text())
    before = conn.execute("SELECT draft_id FROM drafts ORDER BY draft_id").fetchall()
    conn.close()
    assert before
    with open_store(env) as store:
        assert store.version == len(MIGRATIONS)
        after = store.conn.execute("SELECT draft_id FROM drafts ORDER BY draft_id").fetchall()
        assert after == before
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 0
        got = acquire(store, "d-new", opener=lambda: open_store(env), holder=lease.Holder(1, "s"))
        got.release(store.conn)
    fresh_env = env_for(tmp_path / "fresh")
    with open_store(fresh_env) as fresh:
        fresh_schema = normalized_schema(fresh.paths.db)
    assert normalized_schema(paths.db) == fresh_schema


def test_a_v2_database_with_rows_gains_the_lease_table_in_migration_3(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env, migrations=MIGRATIONS[:2]) as old:
        assert old.version == 2
        insert_draft(old.conn, "kept")
        assert not old.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'lease'").fetchone()
    with open_store(env) as store:
        assert store.version == 4 == len(MIGRATIONS)
        assert store.conn.execute("SELECT draft_id FROM drafts").fetchall() == [("kept",)]
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 0
        paths = store.paths
        upgraded = normalized_schema(paths.db)
    with open_store(env_for(tmp_path / "fresh")) as fresh:
        assert upgraded == normalized_schema(fresh.paths.db)


# --- contention -------------------------------------------------------------------


def test_acquire_writes_holder_token_and_expiry(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    pid, start, token, expires = row(store)
    assert (pid, start) == HOLDER_A
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    assert token == got.token
    assert expires == T0_WALL + TTL_SECONDS
    assert setup.events == [("acquired", "d1")]
    assert (TTL_SECONDS, RENEW_INTERVAL_SECONDS) == (60.0, 20.0)


def test_a_second_holder_is_refused_with_exit_12_locked(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    with pytest.raises(LeaseHeld) as info:
        setup.acquire(b, holder=HOLDER_B)
    err = info.value
    assert (err.code, err.exit_code, err.reason) == ("unavailable", 12, "locked")
    assert row(b)[2] != ""
    assert ("acquired", "d1") in setup.events and len(setup.events) == 1


def test_the_same_process_cannot_hold_one_draft_twice(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    with pytest.raises(LeaseHeld):
        setup.acquire(b)


def test_different_drafts_do_not_interact(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    first = setup.acquire(a, "d1")
    second = setup.acquire(b, "d2", holder=HOLDER_B)
    assert first.token != second.token
    first.release(a.conn)
    assert row(b, "d2") != ()


def test_each_acquisition_has_a_new_token(setup: Setup) -> None:
    store = setup.store()
    first = setup.acquire(store)
    assert first.release(store.conn) is True
    assert row(store) == ()
    second = setup.acquire(store)
    assert first.token != second.token


def test_hostile_draft_ids_are_data_not_sql(setup: Setup) -> None:
    store = setup.store()
    hostile = "x'); DROP TABLE lease; --\u0000\U0001f600"
    got = setup.acquire(store, hostile)
    assert row(store, hostile) != ()
    got.release(store.conn)


def test_empty_draft_id_is_refused(setup: Setup) -> None:
    with pytest.raises(ValueError):
        setup.acquire(setup.store(), "")


def test_release_removes_only_its_own_row(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.clock.advance(TTL_SECONDS * 3)
    new = setup.acquire(b, holder=HOLDER_B)
    assert old.release(a.conn) is False
    assert row(b)[2] == new.token
    assert ("released", "d1") not in setup.events


def test_release_twice_is_harmless(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    assert got.release(store.conn) is True
    assert got.release(store.conn) is False
    assert setup.events.count(("released", "d1")) == 1


# --- takeover ---------------------------------------------------------------------


def test_a_dead_holder_is_taken_over_at_once(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    new = setup.acquire(b, holder=HOLDER_B)
    assert new.token != old.token
    assert (row(b)[0], row(b)[1]) == HOLDER_B
    assert new.took_over is True and old.took_over is False
    assert setup.events == [("acquired", "d1"), ("taken_over", "d1")]


def test_a_reused_pid_with_another_start_time_is_dead(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = "boot:999"
    setup.acquire(b, holder=HOLDER_B)
    assert setup.events[-1] == ("taken_over", "d1")


def test_a_live_holder_with_a_current_expiry_is_never_taken_over(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    setup.clock.advance(TTL_SECONDS * 2 - 1)  # expiry passed by less than one TTL
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)


def test_a_live_holder_whose_expiry_passed_by_more_than_one_ttl_is_taken_over(
    setup: Setup,
) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    setup.clock.advance(TTL_SECONDS * 2 + 1)
    setup.acquire(b, holder=HOLDER_B)
    assert setup.events[-1] == ("taken_over", "d1")


def test_an_unknown_start_time_is_treated_as_alive(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = ""
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)


def test_a_holder_recorded_with_an_unknown_start_is_alive_while_its_pid_exists(
    setup: Setup,
) -> None:
    a, b = setup.store(), setup.store()
    setup.procs.table[HOLDER_A[0]] = ""
    setup.acquire(a, holder=(HOLDER_A[0], ""))
    setup.procs.table[HOLDER_A[0]] = "boot:100"
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)


def test_an_expiry_far_in_the_future_does_not_allow_a_takeover(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    setup.acquire(a)
    a.conn.execute("UPDATE lease SET expires_at = ?", (T0_WALL + 10 * TTL_SECONDS,))
    setup.clock.advance(TTL_SECONDS * 5)
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)


def test_losing_a_takeover_race_is_contention_not_a_double_holder(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, c = setup.store(), setup.store(), setup.store()
    setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    third = (4_000_003, "boot:300")
    setup.procs.table[third[0]] = third[1]
    winner: list[lease.Lease] = []
    real = setup.procs.start_time

    fired: list[bool] = []

    def probe(pid: int) -> str | None:
        answer = real(pid)
        if not fired:  # the other contender takes the lease between our read and our write
            fired.append(True)
            winner.append(setup.acquire(c, holder=third))
        return answer

    monkeypatch.setattr(setup.procs, "start_time", probe)
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)
    assert row(b)[2] == winner[0].token


# --- the token check --------------------------------------------------------------


def test_transaction_commits_when_the_token_is_mine(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    with got.transaction(store.conn):
        insert_draft(store.conn, "d1")
    assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1
    assert not store.conn.in_transaction


def test_transaction_rolls_back_on_an_error(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    with pytest.raises(RuntimeError), got.transaction(store.conn):
        insert_draft(store.conn, "d1")
        raise RuntimeError("boom")
    assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0
    assert not store.conn.in_transaction


def test_transaction_refuses_and_changes_nothing_after_a_takeover(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    new = setup.acquire(b, holder=HOLDER_B)
    entered = False
    with pytest.raises(LeaseLost) as info, old.transaction(a.conn):
        entered = True
        insert_draft(a.conn, "d1")
    assert not entered
    assert (info.value.code, info.value.exit_code, info.value.reason) == (
        "unavailable",
        12,
        "locked",
    )
    assert a.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0
    assert not a.conn.in_transaction
    assert old.lost is True
    assert ("lost", "d1") in setup.events
    with new.transaction(b.conn):
        insert_draft(b.conn, "d1")
    assert b.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1


def test_the_token_check_runs_inside_the_write_transaction(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A takeover that lands before the check, after the Python state said held, is caught."""
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    new = setup.acquire(b, holder=HOLDER_B)
    assert old.lost is False  # the holder does not know yet
    with pytest.raises(LeaseLost), old.transaction(a.conn):
        pytest.fail("the body must not run")
    assert new.lost is False


def test_a_transaction_in_a_transaction_is_a_programming_error(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    store.conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(RuntimeError), got.transaction(store.conn):
        pass
    store.conn.execute("ROLLBACK")


def test_a_lease_is_unusable_in_another_process_after_a_fork(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = setup.store()
    got = setup.acquire(store)
    other = os.getpid() + 1
    monkeypatch.setattr(lease.os, "getpid", lambda: other)
    with pytest.raises(LeaseLost), got.transaction(store.conn):
        pass
    with pytest.raises(LeaseLost):
        got.check_fresh()


# --- freshness and suspend --------------------------------------------------------


def test_fresh_check_passes_up_to_one_ttl_and_refuses_after(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.advance(TTL_SECONDS)
    got.check_fresh()
    setup.clock.advance(0.001)
    with pytest.raises(LeaseLost) as info:
        got.check_fresh()
    assert (info.value.exit_code, info.value.reason) == (12, "locked")


def test_fresh_transaction_refuses_when_the_last_renewal_is_too_old(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.advance(TTL_SECONDS + 1)
    with pytest.raises(LeaseLost), got.transaction(store.conn, fresh=True):
        pytest.fail("the body must not run")
    assert row(store) != ()  # the row is still ours; only the caller stops


def test_a_renewal_makes_the_lease_fresh_again(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.advance(TTL_SECONDS - 1)
    got.renew(store.conn)
    setup.clock.advance(TTL_SECONDS - 1)
    got.check_fresh()
    assert row(store)[3] == T0_WALL + (TTL_SECONDS - 1) + TTL_SECONDS


def test_a_suspend_is_seen_through_the_wall_clock(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.suspend(3600)  # the monotonic clock did not move
    with pytest.raises(LeaseLost):
        got.check_fresh()


def test_a_wall_clock_step_backwards_does_not_make_a_stale_lease_fresh(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.advance(TTL_SECONDS + 5)
    setup.clock.wall -= 3600
    with pytest.raises(LeaseLost):
        got.check_fresh()


def test_takeover_after_a_suspend_leaves_the_old_holder_unable_to_write(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    insert_draft(a.conn, "d1")
    old = setup.acquire(a)
    setup.clock.suspend(1800)  # the machine slept; the old holder is still "alive"
    new = setup.acquire(b, holder=HOLDER_B)
    assert setup.events[-1] == ("taken_over", "d1")
    # the old holder wakes: every way in is closed, before and after it learns of the loss
    with pytest.raises(LeaseLost), old.transaction(a.conn):
        pytest.fail("the old holder must not write")
    with pytest.raises(LeaseLost):
        old.renew(a.conn)
    with pytest.raises(LeaseLost), old.transaction(a.conn, fresh=True):
        pytest.fail("the old holder must not write")
    assert old.release(a.conn) is False
    with new.transaction(b.conn):
        b.conn.execute("UPDATE drafts SET title = 'new' WHERE draft_id = 'd1'")
    assert b.conn.execute("SELECT title FROM drafts").fetchone()[0] == "new"
    assert row(b)[2] == new.token


def test_the_old_token_cannot_be_replayed_by_a_fresh_lease_object(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    assert lease.token_matches(a.conn, "d1", old.token) is False
    assert lease.token_matches(a.conn, "d1", "0" * 32) is False


# --- renewal ----------------------------------------------------------------------


def test_renewal_extends_the_expiry_and_keeps_the_lease_over_a_long_wait(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    got = setup.acquire(a, interval=0.005)
    with got.renewing():
        count = 0
        for _ in range(9):  # three TTLs of fake time, in 20 s steps
            setup.clock.advance(RENEW_INTERVAL_SECONDS)
            count = got.renewals
            assert got.wait_renewals(count + 1, timeout=10)
            got.check_fresh()
        with pytest.raises(LeaseHeld):
            setup.acquire(b, holder=HOLDER_B)
        assert row(a)[3] == pytest.approx(
            setup.clock.wall + TTL_SECONDS, abs=RENEW_INTERVAL_SECONDS + 1
        )
    assert got.lost is False


def test_without_renewal_the_same_wait_loses_the_lease(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    got = setup.acquire(a)
    setup.clock.advance(RENEW_INTERVAL_SECONDS * 9)
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost):
        got.check_fresh()


def renewal_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "lease-renewal"]


def test_the_renewal_thread_stops_with_the_context(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.005)
    assert renewal_threads() == []
    with got.renewing():
        assert got.wait_renewals(1, timeout=10)
        assert len(renewal_threads()) == 1
    assert renewal_threads() == []


def test_the_renewal_thread_stops_when_the_body_raises(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.005)
    with pytest.raises(RuntimeError), got.renewing():
        raise RuntimeError("boom")
    assert renewal_threads() == []


def test_the_renewal_thread_reports_a_lost_lease_once_and_stops(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    insert_draft(a.conn, "d1")  # a takeover of a draft that exists, not a deleted draft
    old = setup.acquire(a, interval=0.005)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with old.renewing():
        assert old.wait_lost(timeout=10) is True
        assert old.lost is True
    assert setup.events.count(("lost", "d1")) == 1


def test_a_failed_renewal_is_stalled_once_per_streak_and_recovers(setup: Setup) -> None:
    a = setup.store()
    broken = threading.Event()
    calls = threading.Semaphore(0)
    real_opener = setup.opener

    def opener() -> Store:
        calls.release()
        if broken.is_set():
            raise lease.StateError("unavailable", 12, "state.db is busy; retry later")
        return real_opener()

    got = lease.acquire(
        a,
        "d1",
        opener=opener,
        clock=setup.clock,
        processes=setup.procs,
        holder=lease.Holder(*HOLDER_A),
        on_event=lambda action, did: setup.events.append((action, did)),
        interval=0.005,
    )
    broken.set()
    with got.renewing():
        for _ in range(3):
            assert calls.acquire(timeout=10)
        broken.clear()
        assert got.wait_renewals(1, timeout=10)
    assert setup.events.count(("stalled", "d1")) == 1
    assert got.lost is False


def test_a_failing_event_callback_never_changes_the_lease(setup: Setup) -> None:
    store = setup.store()

    def boom(action: str, draft_id: str) -> None:
        raise OSError("log full")

    got = acquire(
        store,
        "d1",
        opener=setup.opener,
        clock=setup.clock,
        processes=setup.procs,
        holder=lease.Holder(*HOLDER_A),
        on_event=boom,
    )
    assert got.release(store.conn) is True


def test_a_keyboard_interrupt_from_the_acquired_event_leaves_no_lease_row(setup: Setup) -> None:
    store = setup.store()

    def interrupt(action: str, draft_id: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        setup.acquire(store, on_event=interrupt)
    assert row(store) == ()
    assert lease.is_held(store.conn, "d1", clock=setup.clock, processes=setup.procs) is False


def test_a_keyboard_interrupt_from_the_taken_over_event_leaves_no_lease_row(setup: Setup) -> None:
    store = setup.store()
    setup.acquire(store)
    setup.procs.table[HOLDER_A[0]] = None  # the holder died

    def interrupt(action: str, draft_id: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        setup.acquire(store, holder=HOLDER_B, on_event=interrupt)
    assert row(store) == ()


def test_a_renewal_after_the_draft_was_deleted_is_released_silently(setup: Setup) -> None:
    store = setup.store()
    insert_draft(store.conn, "d1")
    got = setup.acquire(store)
    store.conn.execute("DELETE FROM lease WHERE draft_id = 'd1'")  # what T2, T18 and T19 do
    store.conn.execute("DELETE FROM drafts WHERE draft_id = 'd1'")
    with pytest.raises(LeaseLost):
        got.renew(store.conn)
    assert ("lost", "d1") not in setup.events
    assert got.lost is False
    assert got.release(store.conn) is False  # not an error: the row went with the draft


def test_a_renewal_that_finds_another_token_on_an_existing_draft_is_lost(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    insert_draft(a.conn, "d1")
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost):
        old.renew(a.conn)
    assert setup.events.count(("lost", "d1")) == 1
    assert old.lost is True


def test_a_child_process_can_be_started_while_the_renewal_thread_runs(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.001)
    env = {"PATH": ""}
    with got.renewing():
        for _ in range(5):
            res = gateway.run([sys.executable, "-c", "print(1)"], env=env, timeout=60)
            assert res.stdout.strip() == "1"
        assert got.wait_renewals(1, timeout=10)


# --- real processes ---------------------------------------------------------------

CHILD = """
import sys
from pathlib import Path
from ticket_create import lease
from ticket_create.state import open_store

env = {"HOME": sys.argv[1], "XDG_STATE_HOME": sys.argv[2]}
ready, go, mode = Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5]
store = open_store(env)
got = lease.acquire(store, "d1", opener=lambda: open_store(env))
ready.touch()
import time
deadline = time.monotonic() + 60
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if mode == "release":
    got.release(store.conn)
    store.close()
else:
    import os
    os._exit(0)  # a crash: the row stays behind
"""


def run_child(tmp_path: Path, mode: str) -> tuple[threading.Thread, list[gateway.GatewayResult]]:
    env = env_for(tmp_path)
    src = str(Path(__file__).parent.parent / "src")
    sync = tmp_path / "sync"
    sync.mkdir()
    results: list[gateway.GatewayResult] = []
    thread = threading.Thread(
        target=lambda: results.append(
            gateway.run(
                [
                    sys.executable,
                    "-c",
                    CHILD,
                    env["HOME"],
                    env["XDG_STATE_HOME"],
                    str(sync / "ready"),
                    str(sync / "go"),
                    mode,
                ],
                env={"PATH": "", "PYTHONPATH": src},
                timeout=120,
            )
        )
    )
    thread.start()
    deadline = time.monotonic() + 60
    while not (sync / "ready").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (sync / "ready").exists()
    return thread, results


def test_two_real_processes_cannot_hold_one_draft(tmp_path: Path) -> None:
    thread, results = run_child(tmp_path, "release")
    env = env_for(tmp_path)
    try:
        with open_store(env) as store:
            with pytest.raises(LeaseHeld) as info:
                acquire(store, "d1", opener=lambda: open_store(env))
            assert info.value.reason == "locked"
            (tmp_path / "sync" / "go").touch()
            thread.join(timeout=90)
            assert results[0].returncode == 0, results[0].stderr
            got = acquire(store, "d1", opener=lambda: open_store(env))
            assert got.took_over is False
            got.release(store.conn)
    finally:
        (tmp_path / "sync" / "go").touch()
        thread.join(timeout=90)


def test_a_crashed_real_holder_is_taken_over_by_pid_and_start_time(tmp_path: Path) -> None:
    thread, results = run_child(tmp_path, "crash")
    env = env_for(tmp_path)
    try:
        with open_store(env) as store:
            with pytest.raises(LeaseHeld):
                acquire(store, "d1", opener=lambda: open_store(env))
            (tmp_path / "sync" / "go").touch()
            thread.join(timeout=90)
            assert results[0].returncode == 0, results[0].stderr
            events: list[str] = []
            got = acquire(
                store, "d1", opener=lambda: open_store(env), on_event=lambda a, _d: events.append(a)
            )
            assert got.took_over is True
            assert events == ["taken_over"]
            got.release(store.conn)
    finally:
        (tmp_path / "sync" / "go").touch()
        thread.join(timeout=90)


# --- process identity -------------------------------------------------------------


needs_proc = pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="needs /proc")


@needs_proc
def test_own_start_time_is_stable_and_non_empty() -> None:
    first = lease.SYSTEM_PROCESSES.start_time(os.getpid())
    assert first
    assert lease.SYSTEM_PROCESSES.start_time(os.getpid()) == first
    assert lease.own_holder() == lease.Holder(os.getpid(), first)


@needs_proc
def test_a_missing_pid_has_no_start_time() -> None:
    assert lease.SYSTEM_PROCESSES.start_time(2**31 - 1) is None


@needs_proc
def test_a_process_name_with_parentheses_and_spaces_does_not_confuse_the_parser() -> None:
    fields = ["S"] + ["0"] * 18 + ["12345"] + ["0"] * 10
    stat = f"4242 (a) b) c) {' '.join(fields)}\n"
    assert lease._parse_proc_stat(stat) == "12345"
    assert lease._parse_proc_stat("garbage") == ""
    assert lease._parse_proc_stat("1 (x) S 1") == ""


# --- review round 1 ---------------------------------------------------------------


class FlakyConn:
    """A connection that fails on chosen statements; everything else is the real one."""

    def __init__(self, real: sqlite3.Connection, fail_on: str, message: str) -> None:
        self._real = real
        self._fail_on = fail_on
        self._message = message

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if self._fail_on in sql:
            raise sqlite3.OperationalError(self._message)
        return self._real.execute(sql, *args)

    @property
    def in_transaction(self) -> bool:
        return self._real.in_transaction


def flaky_store(store: Store, fail_on: str, message: str = "database is locked") -> Store:
    return SimpleNamespace(conn=FlakyConn(store.conn, fail_on, message))  # type: ignore[return-value]


def test_the_lost_event_fires_outside_any_transaction(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    seen: list[bool] = []

    def on_event(action: str, draft_id: str) -> None:
        if action == "lost":
            seen.append(a.conn.in_transaction)

    old = setup.acquire(a, on_event=on_event)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost), old.transaction(a.conn):
        pytest.fail("the body must not run")
    assert seen == [False]


def test_a_busy_release_leaves_the_renewal_thread_running(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.005)
    during_release = threading.Event()
    real_renew = got.renew

    def spy(conn: sqlite3.Connection) -> None:
        if got._state == "releasing":
            during_release.set()
        real_renew(conn)

    monkeypatch.setattr(got, "renew", spy)

    class WaitsForATick(FlakyConn):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if "BEGIN IMMEDIATE" in sql:
                assert during_release.wait(10), "no renewal tick during the release"
            return super().execute(sql, *args)

    with got.renewing():
        assert got.wait_renewals(1, timeout=10)
        conn = WaitsForATick(a.conn, "BEGIN IMMEDIATE", "database is locked")
        with pytest.raises(StateError) as info:
            got.release(conn)  # type: ignore[arg-type]
        assert info.value.code == "unavailable"
        assert len(renewal_threads()) == 1
        count = got.renewals
        assert got.wait_renewals(count + 1, timeout=10)
        assert got.lost is False
        assert got.release(a.conn) is True
    assert row(a) == ()


def test_the_expiry_takeover_loses_to_a_renewal_between_its_read_and_write(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    holder = setup.acquire(a)
    setup.clock.advance(TTL_SECONDS * 2 + 1)  # expired by more than one TTL, holder alive
    fired: list[bool] = []
    real = setup.clock.monotonic

    def monotonic() -> float:
        if not fired:  # the holder renews after the contender read the row, before its write
            fired.append(True)
            holder.renew(a.conn)
        return real()

    setup.clock.monotonic = monotonic  # type: ignore[method-assign]
    with pytest.raises(LeaseHeld):
        setup.acquire(b, holder=HOLDER_B)
    assert fired == [True]
    assert row(b)[2] == holder.token
    assert holder.lost is False


def test_a_dead_holder_takeover_is_still_token_only(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    holder = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    holder.renew(a.conn)  # a renewal does not make a dead holder alive
    taken = setup.acquire(b, holder=HOLDER_B)
    assert row(b)[2] == taken.token


# --- process identity through ps ---------------------------------------------------


def fake_ps(
    monkeypatch: pytest.MonkeyPatch, **fields: Any
) -> list[tuple[list[str], dict[str, str] | None]]:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def run(argv: list[str], *, env: dict[str, str] | None = None, **_kw: Any) -> Any:
        calls.append((list(argv), env))
        base: dict[str, Any] = {"argv": tuple(argv), "returncode": 0, "stdout": "", "stderr": ""}
        return gateway.GatewayResult(**{**base, **fields})

    monkeypatch.setattr(lease.gateway, "run", run)
    return calls


def test_ps_identity_is_prefixed_and_uses_a_utc_clean_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = fake_ps(monkeypatch, stdout="Mon Jan  1 00:00:00 2026\n")
    assert lease._SystemProcesses._from_ps(123) == "ps:Mon Jan  1 00:00:00 2026"
    argv, env = calls[0]
    assert argv == ["/bin/ps", "-o", "lstart=", "-p", "123"]
    assert env is not None
    assert env["TZ"] == "UTC" and env["LC_ALL"] == "C" and env["PATH"] == ""


def test_ps_says_no_such_process_only_for_exit_1_with_no_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ps(monkeypatch, returncode=1)
    assert lease._SystemProcesses._from_ps(123) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"returncode": None, "timed_out": True},
        {"returncode": None, "not_found": True},
        {"returncode": 2, "stderr": "boom"},
        {"returncode": 0, "stdout": ""},
    ],
)
def test_ps_failures_are_an_unreadable_identity_so_the_holder_counts_as_alive(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    fake_ps(monkeypatch, **fields)
    assert lease._SystemProcesses._from_ps(123) == ""


# --- errors from the database -------------------------------------------------------


def test_a_busy_first_read_in_acquire_is_unavailable_not_a_raw_error(setup: Setup) -> None:
    store = setup.store()
    with pytest.raises(StateError) as info:
        setup.acquire(flaky_store(store, "SELECT pid"))
    assert (info.value.code, info.value.exit_code) == ("unavailable", 12)


def test_a_missing_lease_table_is_an_internal_error_not_a_raw_one(setup: Setup) -> None:
    store = setup.store()
    store.conn.execute("DROP TABLE lease")
    with pytest.raises(StateError) as info:
        setup.acquire(store)
    assert (info.value.code, info.value.exit_code) == ("internal", 1)


def test_token_matches_maps_database_errors(setup: Setup) -> None:
    store = setup.store()
    with pytest.raises(StateError) as busy:
        lease.token_matches(flaky_store(store, "SELECT 1").conn, "d1", "a" * 32)  # type: ignore[arg-type]
    assert busy.value.code == "unavailable"
    with pytest.raises(StateError) as other:
        lease.token_matches(
            flaky_store(store, "SELECT 1", "disk I/O error").conn,  # type: ignore[arg-type]
            "d1",
            "a" * 32,
        )
    assert (other.value.code, other.value.exit_code) == ("internal", 1)


def test_a_busy_commit_is_unavailable_and_rolls_back(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    conn = FlakyConn(store.conn, "COMMIT", "database is locked")
    with pytest.raises(StateError) as info, got.transaction(conn):  # type: ignore[arg-type]
        insert_draft(store.conn, "d1")
    assert info.value.code == "unavailable"
    assert not store.conn.in_transaction
    assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0


def test_a_body_that_ends_the_transaction_itself_is_a_clear_error(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    with pytest.raises(RuntimeError, match="ended the transaction"), got.transaction(store.conn):
        store.conn.execute("COMMIT")
    assert not store.conn.in_transaction


@pytest.mark.parametrize("pid", [0, -1])
def test_a_holder_with_a_non_positive_pid_is_refused(setup: Setup, pid: int) -> None:
    with pytest.raises(ValueError):
        setup.acquire(setup.store(), holder=(pid, "s"))


@pytest.mark.parametrize(
    "values",
    [
        "NULL, 'x', 'tok', 1.0",  # no pid
        "'text', 'x', 'tok', 1.0",  # pid as text
        "1, 'x', NULL, 1.0",  # no token
        "1, 'x', 'tok', NULL",  # no expiry
        "1, 'x', 'tok', 'soon'",  # expiry as text
        "1, NULL, 'tok', 1.0",  # no start time
        "0, 'x', 'tok', 1.0",  # pid zero
        "-5, 'x', 'tok', 1.0",  # negative pid
    ],
)
def test_a_malformed_lease_row_is_an_internal_error_with_a_constant_message(
    setup: Setup, values: str
) -> None:
    store = setup.store()
    store.conn.execute("DROP TABLE lease")
    store.conn.execute("CREATE TABLE lease (draft_id, pid, start_time, token, expires_at)")
    store.conn.execute(f"INSERT INTO lease VALUES ('d1', {values})")  # noqa: S608
    with pytest.raises(StateError) as info:
        setup.acquire(store)
    assert (info.value.code, info.value.exit_code) == ("internal", 1)
    assert "tok" not in str(info.value) and "soon" not in str(info.value)


# --- draft ids and intervals ----------------------------------------------------------


def test_a_draft_id_that_is_not_utf8_encodable_is_refused(setup: Setup) -> None:
    with pytest.raises(ValueError):
        setup.acquire(setup.store(), "bad\ud800id")


def test_a_draft_id_is_capped_at_256_characters(setup: Setup) -> None:
    store = setup.store()
    with pytest.raises(ValueError):
        setup.acquire(store, "x" * 257)
    got = setup.acquire(store, "x" * 256)
    assert got.release(store.conn) is True


@pytest.mark.parametrize(
    "interval", [0, -1, 0.0, float("nan"), float("inf"), 1e30, TTL_SECONDS, True, "5", None]
)
def test_an_unusable_renewal_interval_is_refused(setup: Setup, interval: Any) -> None:
    with pytest.raises(ValueError):
        setup.acquire(setup.store(), interval=interval)


def test_an_interval_just_under_the_ttl_is_accepted(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store, interval=TTL_SECONDS - 1)
    assert got.release(store.conn) is True


# --- use in a forked child ------------------------------------------------------------


def test_the_state_readers_do_not_block_in_a_forked_child(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fork can leave the state lock held by a thread that no longer exists.

    The scan test bans forking outside the gateway, so the child is simulated: another
    thread owns the lock while the lease believes it runs in a different process.
    """
    got = setup.acquire(setup.store())
    holding = threading.Event()
    release_lock = threading.Event()

    def hold() -> None:
        with got._cond:
            holding.set()
            release_lock.wait(30)

    holder_thread = threading.Thread(target=hold)
    holder_thread.start()
    assert holding.wait(10)
    answers: list[object] = []

    def readers() -> None:
        answers.extend(
            [
                got.lost,
                got.renewals,
                got.wait_renewals(5, timeout=1.0),
                got.wait_lost(timeout=1.0),
            ]
        )

    other = os.getpid() + 1
    monkeypatch.setattr(lease.os, "getpid", lambda: other)
    reader = threading.Thread(target=readers)
    try:
        reader.start()
        reader.join(timeout=10)
        finished = not reader.is_alive()
    finally:
        release_lock.set()
        holder_thread.join(timeout=10)
        reader.join(timeout=10)
    assert finished, "a reader blocked on the state lock"
    assert answers == [True, 0, False, True]


def test_wait_lost_returns_false_on_timeout_while_the_lease_is_held(setup: Setup) -> None:
    got = setup.acquire(setup.store())
    assert got.wait_lost(timeout=0.01) is False


# --- review round 2 ---------------------------------------------------------------


class FlipAfterFirstExit:
    """The state lock; after its first release a release starts (the check-to-use window)."""

    def __init__(self, real: threading.Condition, flip: Callable[[], None]) -> None:
        self._real = real
        self._flip = flip
        self._done = False

    def __enter__(self) -> bool:
        return self._real.__enter__()

    def __exit__(self, *exc: Any) -> None:
        self._real.__exit__(*exc)
        if not self._done:
            self._done = True
            self._flip()

    def notify_all(self) -> None:
        self._real.notify_all()

    def wait_for(self, predicate: Callable[[], bool], timeout: float | None = None) -> bool:
        return self._real.wait_for(predicate, timeout)


def test_a_release_starting_right_after_the_renewal_check_does_not_kill_the_thread(
    setup: Setup,
) -> None:
    a = setup.store()
    got = setup.acquire(a)

    def start_release() -> None:
        got._state = "releasing"

    got._cond = FlipAfterFirstExit(got._cond, start_release)  # type: ignore[assignment]
    got.renew(a.conn)  # must neither raise LeaseLost nor leave the lease unusable
    got._state = "held"  # the release failed busy and put the state back
    got.renew(a.conn)
    assert got.lost is False


def test_a_failed_rollback_in_the_mismatch_path_is_a_state_error_not_a_raw_one(
    setup: Setup,
) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    conn = FlakyConn(a.conn, "ROLLBACK", "database is locked")
    with pytest.raises(StateError) as info, old.transaction(conn):  # type: ignore[arg-type]
        pytest.fail("the body must not run")
    assert info.value.code == "unavailable"
    a.conn.execute("ROLLBACK")


def test_a_rollback_that_ended_the_transaction_but_raised_is_not_repeated(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    rollbacks: list[str] = []

    class RollsBackThenFails(FlakyConn):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if "ROLLBACK" in sql:
                rollbacks.append(sql)
                self._real.execute(sql)
                raise sqlite3.OperationalError("disk I/O error")
            return self._real.execute(sql, *args)

    conn = RollsBackThenFails(a.conn, "", "")
    with pytest.raises(StateError) as info, old.transaction(conn):  # type: ignore[arg-type]
        pytest.fail("the body must not run")
    assert info.value.code == "internal"
    assert len(rollbacks) == 1
    assert not a.conn.in_transaction


def test_release_wakes_the_waiters_and_they_answer_false(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a)
    answers: dict[str, bool] = {}

    def waiter(name: str, call: Callable[[], bool]) -> None:
        answers[name] = call()

    threads = [
        threading.Thread(
            target=waiter, args=("renewals", lambda: got.wait_renewals(1, timeout=60))
        ),
        threading.Thread(target=waiter, args=("lost", lambda: got.wait_lost(timeout=60))),
    ]
    for t in threads:
        t.start()
    time.sleep(0.1)
    started = time.monotonic()
    assert got.release(a.conn) is True
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads)
    assert time.monotonic() - started < 10
    assert answers == {"renewals": False, "lost": False}


# --- drafts under the lease transaction ---------------------------------------------------

DRAFT_ID = "a" * 32


def test_update_draft_commits_inside_a_lease_transaction(setup: Setup) -> None:
    store = setup.store()
    insert_draft(store.conn, DRAFT_ID)
    got = setup.acquire(store)
    with got.transaction(store.conn):
        assert drafts.update_draft(
            store.conn, DRAFT_ID, {"title": "New"}, expect={"status": "ready"}, now="later"
        )
    assert store.conn.execute("SELECT title, updated_at FROM drafts").fetchone() == ("New", "later")
    assert not store.conn.in_transaction


def test_update_draft_is_not_applied_when_the_lease_was_taken_over(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    insert_draft(a.conn, DRAFT_ID)
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost), old.transaction(a.conn):
        drafts.update_draft(a.conn, DRAFT_ID, {"title": "Stale"})
    assert a.conn.execute("SELECT title FROM drafts").fetchone() == (None,)


def test_update_draft_rolls_back_with_the_lease_transaction_on_an_error(setup: Setup) -> None:
    store = setup.store()
    insert_draft(store.conn, DRAFT_ID)
    got = setup.acquire(store)
    with pytest.raises(ZeroDivisionError), got.transaction(store.conn):
        drafts.update_draft(store.conn, DRAFT_ID, {"title": "Half"})
        raise ZeroDivisionError
    assert store.conn.execute("SELECT title FROM drafts").fetchone() == (None,)


def test_a_renewal_after_a_takeover_of_a_draft_with_no_row_yet_is_lost(setup: Setup) -> None:
    a, b = setup.store(), setup.store()  # gate.enter holds the lease before the drafts row exists
    old = setup.acquire(a)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost):
        old.renew(a.conn)
    assert setup.events.count(("lost", "d1")) == 1
    assert old.lost is True


def test_a_renewal_with_the_draft_gone_but_another_lease_row_is_lost(setup: Setup) -> None:
    store = setup.store()
    insert_draft(store.conn, "d1")
    got = setup.acquire(store)
    store.conn.execute("DELETE FROM drafts WHERE draft_id = 'd1'")
    store.conn.execute("UPDATE lease SET token = ? WHERE draft_id = 'd1'", ("f" * 32,))
    with pytest.raises(LeaseLost):
        got.renew(store.conn)
    assert setup.events.count(("lost", "d1")) == 1
    assert got.lost is True


def test_a_renewal_with_no_draft_and_no_lease_row_is_released_silently(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)  # a draft that never got its row, then its lease row went away
    store.conn.execute("DELETE FROM lease WHERE draft_id = 'd1'")
    with pytest.raises(LeaseLost):
        got.renew(store.conn)
    assert ("lost", "d1") not in setup.events
    assert got.lost is False


def test_a_renewal_with_the_draft_present_and_no_lease_row_is_lost(setup: Setup) -> None:
    store = setup.store()
    insert_draft(store.conn, "d1")
    got = setup.acquire(store)
    store.conn.execute("DELETE FROM lease WHERE draft_id = 'd1'")
    with pytest.raises(LeaseLost):
        got.renew(store.conn)
    assert setup.events.count(("lost", "d1")) == 1
