"""The per-draft lease: contention, renewal, takeover, suspend and the token check."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ticket_create import gateway, lease
from ticket_create.lease import (
    RENEW_INTERVAL_SECONDS,
    TTL_SECONDS,
    LeaseHeld,
    LeaseLost,
    acquire,
)
from ticket_create.state import MIGRATIONS, Store, ensure_state_dir, open_store

V2_FIXTURE = Path(__file__).parent / "fixtures" / "state-v2.sql"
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
        return acquire(
            store,
            draft_id,
            opener=self.opener,
            clock=self.clock,
            processes=self.procs,
            holder=lease.Holder(*holder),
            on_event=lambda action, did: self.events.append((action, did)),
            **kw,  # type: ignore[arg-type]
        )


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    s = Setup(tmp_path)
    yield s
    for store in s.stores:
        store.close()


def row(store: Store, draft_id: str = "d1") -> tuple[object, ...] | None:
    return store.conn.execute(
        "SELECT pid, start_time, token, expires_at FROM lease WHERE draft_id = ?", (draft_id,)
    ).fetchone()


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


def test_frozen_v2_fixture_has_the_same_lease_schema_and_opens(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.executescript(V2_FIXTURE.read_text())
    fixture_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'lease'").fetchone()[0]
    conn.close()
    with open_store(env) as store:
        fresh_sql = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'lease'"
        ).fetchone()[0]
        assert "".join(fixture_sql.split()).lower() == "".join(fresh_sql.split()).lower()
        rows = store.conn.execute("SELECT draft_id, pid FROM lease").fetchall()
        assert rows == [("old-1", 4242)]


# --- contention -------------------------------------------------------------------


def test_acquire_writes_holder_token_and_expiry(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    pid, start, token, expires = row(store)  # type: ignore[misc]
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
    assert row(b)[2] != ""  # type: ignore[index]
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
    assert row(b, "d2") is not None


def test_each_acquisition_has_a_new_token(setup: Setup) -> None:
    store = setup.store()
    first = setup.acquire(store)
    assert first.release(store.conn) is True
    assert row(store) is None
    second = setup.acquire(store)
    assert first.token != second.token


def test_hostile_draft_ids_are_data_not_sql(setup: Setup) -> None:
    store = setup.store()
    hostile = "x'); DROP TABLE lease; --\u0000\U0001f600"
    got = setup.acquire(store, hostile)
    assert row(store, hostile) is not None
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
    assert row(b)[2] == new.token  # type: ignore[index]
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
    assert (row(b)[0], row(b)[1]) == HOLDER_B  # type: ignore[index]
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
    assert row(b)[2] == winner[0].token  # type: ignore[index]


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
    assert (info.value.code, info.value.exit_code, info.value.reason) == ("unavailable", 12, "locked")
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
    assert row(store) is not None  # the row is still ours; only the caller stops


def test_a_renewal_makes_the_lease_fresh_again(setup: Setup) -> None:
    store = setup.store()
    got = setup.acquire(store)
    setup.clock.advance(TTL_SECONDS - 1)
    got.renew(store.conn)
    setup.clock.advance(TTL_SECONDS - 1)
    got.check_fresh()
    assert row(store)[3] == T0_WALL + (TTL_SECONDS - 1) + TTL_SECONDS  # type: ignore[index]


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
    assert row(b)[2] == new.token  # type: ignore[index]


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
        assert row(a)[3] == pytest.approx(setup.clock.wall + TTL_SECONDS, abs=RENEW_INTERVAL_SECONDS + 1)  # type: ignore[index]
    assert got.lost is False


def test_without_renewal_the_same_wait_loses_the_lease(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    got = setup.acquire(a)
    setup.clock.advance(RENEW_INTERVAL_SECONDS * 9)
    setup.acquire(b, holder=HOLDER_B)
    with pytest.raises(LeaseLost):
        got.check_fresh()


def test_the_renewal_thread_stops_with_the_context(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.005)
    before = threading.active_count()
    with got.renewing():
        assert got.wait_renewals(1, timeout=10)
        assert threading.active_count() == before + 1
    assert threading.active_count() == before


def test_the_renewal_thread_stops_when_the_body_raises(setup: Setup) -> None:
    a = setup.store()
    got = setup.acquire(a, interval=0.005)
    before = threading.active_count()
    with pytest.raises(RuntimeError), got.renewing():
        raise RuntimeError("boom")
    assert threading.active_count() == before


def test_the_renewal_thread_reports_a_lost_lease_once_and_stops(setup: Setup) -> None:
    a, b = setup.store(), setup.store()
    old = setup.acquire(a, interval=0.005)
    setup.procs.table[HOLDER_A[0]] = None
    setup.acquire(b, holder=HOLDER_B)
    with old.renewing():
        deadline = time.monotonic() + 10
        while not old.lost and time.monotonic() < deadline:
            threading.Event().wait(0.005)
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


def test_the_lease_module_starts_no_process_of_its_own() -> None:
    """The scan test covers the whole tree; this pins that no fallback shells out here."""
    source = (Path(lease.__file__)).read_text()
    assert "subprocess" not in source


def test_hold_helper_types_are_exported() -> None:
    # a small public surface the callers (gate, create) rely on
    for name in ("acquire", "Lease", "LeaseHeld", "LeaseLost", "Holder", "token_matches"):
        assert name in lease.__all__
