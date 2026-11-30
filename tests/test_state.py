"""State directory and SQLite store: modes, refusals, migrations, concurrency."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ticket_create import gateway, state
from ticket_create.state import (
    MIGRATIONS,
    StateError,
    ensure_state_dir,
    open_state_file,
    open_store,
    state_dir,
)

V1_FIXTURE = Path(__file__).parent / "fixtures" / "state-v1.sql"
DEFS = Path(__file__).parent.parent / "schemas" / "defs.json"


def env_for(tmp_path: Path) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(tmp_path / "xdg-state"), "HOME": str(tmp_path / "home")}


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# --- location -------------------------------------------------------------


def test_state_dir_uses_xdg_state_home(tmp_path: Path) -> None:
    assert state_dir({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "ticket-create"


def test_state_dir_falls_back_to_home(tmp_path: Path) -> None:
    assert state_dir({"HOME": str(tmp_path)}) == tmp_path / ".local" / "state" / "ticket-create"


@pytest.mark.parametrize("xdg", ["", "relative/dir", "."])
def test_state_dir_ignores_relative_or_empty_xdg(tmp_path: Path, xdg: str) -> None:
    got = state_dir({"XDG_STATE_HOME": xdg, "HOME": str(tmp_path)})
    assert got == tmp_path / ".local" / "state" / "ticket-create"


# --- modes -----------------------------------------------------------------


def test_directories_are_0700_and_files_0600(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        store = open_store(env_for(tmp_path))
    finally:
        os.umask(old)
    with store:
        paths = store.paths
        assert mode_of(paths.root) == 0o700
        for sub in ("prompts", "results", "tmp"):
            assert mode_of(paths.subdir(sub)) == 0o700
        assert mode_of(paths.db) == 0o600
        for suffix in ("-wal", "-shm"):
            side = Path(str(paths.db) + suffix)
            if side.exists():
                assert mode_of(side) == 0o600
        os.close(open_state_file(paths.log, append=True))
        os.close(open_state_file(paths.audit, append=True))
        assert mode_of(paths.log) == 0o600
        assert mode_of(paths.audit) == 0o600


def test_loose_modes_owned_by_caller_are_tightened(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    paths.root.chmod(0o755)
    paths.subdir("tmp").chmod(0o777)
    paths.log.write_text("")
    paths.log.chmod(0o666)
    ensure_state_dir(env)
    os.close(open_state_file(paths.log, append=True))
    assert mode_of(paths.root) == 0o700
    assert mode_of(paths.subdir("tmp")) == 0o700
    assert mode_of(paths.log) == 0o600


def test_restrictive_umask_still_gives_exact_modes(tmp_path: Path) -> None:
    old = os.umask(0o077)
    try:
        with open_store(env_for(tmp_path)) as store:
            paths = store.paths
    finally:
        os.umask(old)
    assert mode_of(paths.root) == 0o700
    assert mode_of(paths.db) == 0o600


# --- refusals ----------------------------------------------------------------


def test_symlinked_state_directory_is_refused(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    parent = Path(env["XDG_STATE_HOME"])
    parent.mkdir(parents=True)
    (parent / "ticket-create").symlink_to(target)
    with pytest.raises(StateError) as info:
        ensure_state_dir(env)
    assert info.value.exit_code == 1
    assert list(target.iterdir()) == []


def test_symlinked_subdirectory_is_refused(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    target = tmp_path / "elsewhere"
    target.mkdir()
    paths.subdir("prompts").rmdir()
    paths.subdir("prompts").symlink_to(target)
    with pytest.raises(StateError):
        ensure_state_dir(env)


@pytest.mark.parametrize("name", ["state.db", "log.jsonl", "audit.jsonl"])
def test_symlinked_state_file_is_refused(tmp_path: Path, name: str) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (paths.root / name).symlink_to(victim)
    with pytest.raises(StateError) as info:
        if name == "state.db":
            open_store(env)
        else:
            open_state_file(paths.root / name, append=True)
    assert info.value.exit_code == 1
    assert victim.read_text() == "keep"
    assert mode_of(victim) != 0o000


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_symlinked_sqlite_sidecar_is_refused(tmp_path: Path, suffix: str) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    Path(str(paths.db) + suffix).symlink_to(victim)
    with pytest.raises(StateError):
        open_store(env)
    assert victim.read_text() == "keep"


def test_foreign_owned_state_file_and_directory_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    os.close(open_state_file(paths.log, append=True))
    real = os.geteuid()
    monkeypatch.setattr(state.os, "geteuid", lambda: real + 1)
    with pytest.raises(StateError, match="not owned"):
        open_state_file(paths.log, append=True)
    with pytest.raises(StateError, match="not owned"):
        ensure_state_dir(env)
    with pytest.raises(StateError, match="not owned"):
        open_store(env)


def test_fifo_state_file_is_refused(tmp_path: Path) -> None:
    paths = ensure_state_dir(env_for(tmp_path))
    os.mkfifo(paths.log)
    with pytest.raises(StateError, match="not a regular file"):
        open_state_file(paths.log, append=True)


def test_hard_linked_state_file_is_refused(tmp_path: Path) -> None:
    paths = ensure_state_dir(env_for(tmp_path))
    other = tmp_path / "other"
    other.write_text("x")
    os.link(other, paths.audit)
    with pytest.raises(StateError, match="hard link"):
        open_state_file(paths.audit, append=True)


def test_error_messages_do_not_echo_the_state_path(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    paths.log.symlink_to(tmp_path / "nowhere")
    with pytest.raises(StateError) as info:
        open_state_file(paths.log, append=True)
    assert str(tmp_path) not in str(info.value)


# --- store and pragmas -------------------------------------------------------


def test_store_opens_in_wal_mode_with_pragmas(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store:
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == state.BUSY_TIMEOUT_MS
        assert store.version == len(MIGRATIONS)


def test_first_migration_creates_meta_drafts_and_attempts(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store:
        tables = {
            r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"meta", "drafts", "attempts"} <= tables
        row = store.conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        assert row[0] == str(len(MIGRATIONS))


def test_reopening_is_idempotent_and_keeps_rows(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env) as store:
        insert_draft(store.conn, "d1")
    with open_store(env) as store:
        assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1


def insert_draft(conn: sqlite3.Connection, draft_id: str) -> None:
    conn.execute(
        "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project) "
        "VALUES (?, 'ready', 'headless', 't', 't', 's', 'p')",
        (draft_id,),
    )


def test_attempts_cascade_and_foreign_keys_hold(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store:
        c = store.conn
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
                "key, started_at) VALUES ('missing', 1, 0, 's', 'p', 'a', 'k', 't')"
            )
        insert_draft(c, "d1")
        c.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
            "key, started_at) VALUES ('d1', 1, 0, 's', 'p', 'a', 'k', 't')"
        )
        assert c.execute("SELECT outcome FROM attempts").fetchone()[0] == "unknown"
        c.execute("DELETE FROM drafts WHERE draft_id = 'd1'")
        assert c.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


def test_hostile_text_is_stored_as_data(tmp_path: Path) -> None:
    hostile = "x'); DROP TABLE drafts; --\u0000\U0001f600" + "A" * 100_000
    with open_store(env_for(tmp_path)) as store:
        insert_draft(store.conn, hostile)
        row = store.conn.execute("SELECT draft_id FROM drafts").fetchone()
        assert row[0] == hostile
        assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1


def test_invalid_status_is_rejected(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store, pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project) "
            "VALUES ('d', 'bogus', 'headless', 't', 't', 's', 'p')"
        )


# --- migrations --------------------------------------------------------------

V2_TEST: state.Migration = (
    "ALTER TABLE drafts ADD COLUMN extra TEXT",
    "CREATE TABLE lease_test (draft_id TEXT PRIMARY KEY) STRICT",
)


def make_v1_fixture(path: Path) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript(V1_FIXTURE.read_text())
    conn.close()


def test_migration_from_older_fixture_applies_and_keeps_rows(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    with open_store(env, migrations=(*MIGRATIONS, V2_TEST)) as store:
        assert store.version == len(MIGRATIONS) + 1
        rows = store.conn.execute("SELECT draft_id, title, extra FROM drafts ORDER BY 1").fetchall()
        assert rows == [("old-1", "First", None), ("old-2", "Second", None)]
        assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1
        assert store.conn.execute("SELECT count(*) FROM lease_test").fetchone()[0] == 0
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_v1_fixture_opens_with_current_migrations_and_keeps_rows(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    with open_store(env) as store:
        assert store.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 2


def test_failed_migration_rolls_back_completely(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    broken: state.Migration = ("CREATE TABLE half (a TEXT)", "THIS IS NOT SQL")
    with pytest.raises(StateError):
        open_store(env, migrations=(*MIGRATIONS, broken))
    with open_store(env) as store:
        names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
        assert "half" not in names
        assert store.version == len(MIGRATIONS)


def test_newer_database_exits_12_and_changes_nothing(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("UPDATE meta SET value = ?", (str(len(MIGRATIONS) + 5),))
    conn.close()
    before = paths.db.read_bytes()
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.code == "schema_newer"
    assert info.value.exit_code == 12
    assert str(len(MIGRATIONS) + 5) in str(info.value)
    assert paths.db.read_bytes() == before
    assert not Path(str(paths.db) + "-wal").exists()


@pytest.mark.parametrize(
    "bad",
    ["", "abc", "-1", "+1", "1.5", "٣", "1 ", " 1", "1\n", "01", "00", "1" * 10, "9" * 5000],
)
def test_malformed_version_is_internal_not_a_migration(tmp_path: Path, bad: str) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("UPDATE meta SET value = ?", (bad,))
    conn.close()
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.exit_code == 1
    assert "1" * 13 not in str(info.value)
    assert "9" * 13 not in str(info.value)
    assert len(str(info.value)) < 120


def test_non_database_file_is_a_descriptive_error(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    paths.db.write_bytes(b"this is not a database " * 100)
    paths.db.chmod(0o600)
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.exit_code == 1
    assert "state.db" in str(info.value)


def test_foreign_sqlite_database_is_refused_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state, "BUSY_TIMEOUT_MS", 300)
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("CREATE TABLE other (a)")
    conn.close()
    paths.db.chmod(0o600)
    with pytest.raises(StateError, match="not a ticket-create database"):
        open_store(env)
    conn = sqlite3.connect(paths.db)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    conn.close()
    assert names == {"other"}


def test_truncated_database_is_a_descriptive_error(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env) as store:
        paths = store.paths
    data = paths.db.read_bytes()
    paths.db.write_bytes(data[:50])
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.exit_code == 1


# --- concurrency -------------------------------------------------------------


def test_concurrent_opens_of_a_fresh_database_migrate_once(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    ensure_state_dir(env)
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []
    counts: list[int] = []
    lock = threading.Lock()
    opened = threading.Barrier(4)

    def worker(i: int) -> None:
        # a connection belongs to its thread: open, write, read and close here
        try:
            barrier.wait(timeout=10)
            with open_store(env) as s:
                assert s.version == len(MIGRATIONS)
                insert_draft(s.conn, f"d{i}")
                opened.wait(timeout=10)
                count = s.conn.execute("SELECT count(*) FROM drafts").fetchone()[0]
                with lock:
                    counts.append(count)
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert counts == [4, 4, 4, 4]


def test_reader_is_not_blocked_by_an_open_write_transaction(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env) as writer, open_store(env) as reader:
        writer.conn.execute("BEGIN IMMEDIATE")
        insert_draft(writer.conn, "pending")
        assert reader.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0
        writer.conn.execute("COMMIT")
        assert reader.conn.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1


# --- round 1: concurrent first open ----------------------------------------------


def hooked_connection(after: int, hook: Callable[[], None]) -> type[sqlite3.Connection]:
    """A connection class that runs ``hook`` once, right after its ``after``-th execute."""

    class Hooked(sqlite3.Connection):
        calls = 0

        def execute(self, *args, **kwargs):  # type: ignore[no-untyped-def,override]
            result = super().execute(*args, **kwargs)
            Hooked.calls += 1
            if Hooked.calls == after:
                hook()
            return result

    return Hooked


def test_version_is_read_in_one_snapshot_across_a_concurrent_bootstrap(tmp_path: Path) -> None:
    path = tmp_path / "snap.db"
    setup = sqlite3.connect(path, isolation_level=None)
    setup.execute("PRAGMA journal_mode = WAL")
    setup.execute("CREATE TABLE seed (a)")
    setup.execute("DROP TABLE seed")
    setup.close()

    def bootstrap_elsewhere() -> None:
        other = sqlite3.connect(path, isolation_level=None)
        state.migrate(other)
        other.close()

    # after BEGIN and the first read of sqlite_master
    factory = hooked_connection(2, bootstrap_elsewhere)
    conn = sqlite3.connect(path, isolation_level=None, factory=factory)
    try:
        snap = state._read_version(conn)
    finally:
        conn.close()
    # the other process finished the whole migration between the reads; the snapshot
    # still shows one consistent (empty) database, never "tables but no meta"
    assert snap.version == 0


def test_tables_without_meta_are_retried_until_the_deadline_then_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state, "BUSY_TIMEOUT_MS", 600)
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("CREATE TABLE other (a)")
    conn.close()
    started = time.monotonic()
    with pytest.raises(StateError, match="not a ticket-create database"):
        open_store(env)
    assert time.monotonic() - started >= 0.5


def test_a_database_that_becomes_ready_during_the_retry_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = env_for(tmp_path)
    ensure_state_dir(env)
    real = state._read_version
    seen = {"n": 0}

    def flaky(conn, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["n"] += 1
        if seen["n"] <= 3:
            raise state._NotReady("state.db is not a ticket-create database (no meta table)")
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(state, "_read_version", flaky)
    with open_store(env) as store:
        assert store.version == len(MIGRATIONS)
    assert seen["n"] >= 4


def test_wal_switch_waits_for_a_lock_holder_instead_of_failing(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    holder = sqlite3.connect(paths.db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.4, holder.execute, ["ROLLBACK"])
    release.start()
    try:
        with open_store(env) as store:
            assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        release.join()
        holder.close()


def test_the_open_deadline_is_one_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "BUSY_TIMEOUT_MS", 1000)
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    holder = sqlite3.connect(paths.db, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        with pytest.raises(StateError) as info:
            open_store(env)
        elapsed = time.monotonic() - started
    finally:
        holder.close()
    assert (info.value.code, info.value.exit_code) == ("unavailable", 12)
    assert elapsed < 1.6


def test_the_migration_lock_wait_shares_the_same_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state, "BUSY_TIMEOUT_MS", 1000)
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    holder = sqlite3.connect(paths.db, isolation_level=None)
    holder.execute("PRAGMA journal_mode = WAL")
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(StateError) as info:
            open_store(env)
        elapsed = time.monotonic() - started
    finally:
        holder.close()
    assert (info.value.code, info.value.exit_code) == ("unavailable", 12)
    assert elapsed < 1.6


CHILD = """
import os, sys, time
from ticket_create.state import open_store
ready, go = sys.argv[1], sys.argv[2]
open(ready, "w").close()
end = time.monotonic() + 30
while not os.path.exists(go):
    if time.monotonic() > end:
        sys.exit(3)
    time.sleep(0.001)
with open_store() as store:
    print(store.version)
"""


def test_concurrent_opens_from_separate_processes_migrate_once(tmp_path: Path) -> None:
    count = 6
    src = str(Path(__file__).parent.parent / "src")
    env = {
        "PATH": "",
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "PYTHONPATH": src,
    }
    sync = tmp_path / "sync"
    sync.mkdir()
    go = sync / "go"

    results: list[gateway.GatewayResult | None] = [None] * count

    def launch(i: int) -> None:
        results[i] = gateway.run(
            [sys.executable, "-c", CHILD, str(sync / f"ready{i}"), str(go)],
            env=env,
            timeout=60,
        )

    threads = [threading.Thread(target=launch, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and len(list(sync.glob("ready*"))) < count:
        time.sleep(0.01)
    assert len(list(sync.glob("ready*"))) == count
    go.touch()
    for t in threads:
        t.join(timeout=90)
    for res in results:
        assert res is not None
        assert (res.returncode, res.stderr) == (0, ""), res.stderr
        assert res.stdout.strip() == str(len(MIGRATIONS))
    with open_store({"XDG_STATE_HOME": env["XDG_STATE_HOME"], "HOME": env["HOME"]}) as store:
        assert store.version == len(MIGRATIONS)
        assert store.conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 1


# --- round 1: schema --------------------------------------------------------------


def test_attempts_columns_match_the_pinned_schema(tmp_path: Path) -> None:
    props = set(json.loads(DEFS.read_text())["$defs"]["attempt"]["properties"])
    with open_store(env_for(tmp_path)) as store:
        columns = {r[1] for r in store.conn.execute("PRAGMA table_info(attempts)")}
    assert props <= columns
    assert columns - props <= {"draft_id", "ended_at"}
    assert "code" not in columns and "dedupe_key" not in columns


def test_attempt_key_is_the_dedupe_key_and_ticket_key_is_nullable(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store:
        c = store.conn
        insert_draft(c, "d1")
        c.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
            "key, started_at) VALUES ('d1', 1, 0, 's', 'p', 'a', 'ticket-create:d1', 't')"
        )
        row = c.execute("SELECT key, ticket_key FROM attempts").fetchone()
        assert row == ("ticket-create:d1", None)
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
                "started_at) VALUES ('d1', 2, 0, 's', 'p', 'a', 't')"
            )


def test_attempt_outcome_is_a_closed_set(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store:
        c = store.conn
        insert_draft(c, "d1")
        for n, outcome in enumerate(("unknown", "created", "reused", "failed"), start=1):
            # An attempt is born unknown; the other outcomes are reached by overwriting it.
            c.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
                "key, started_at) VALUES ('d1', ?, 0, 's', 'p', 'a', 'k', 't')",
                (n,),
            )
            if outcome != "unknown":
                c.execute(
                    "UPDATE attempts SET outcome = ?, ticket_key = ? WHERE n = ?",
                    (outcome, None if outcome == "failed" else "T-1", n),
                )
        outcomes = c.execute("SELECT outcome FROM attempts ORDER BY n").fetchall()
        assert [o for (o,) in outcomes] == ["unknown", "created", "reused", "failed"]
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
                "key, started_at, outcome) VALUES ('d1', 9, 0, 's', 'p', 'a', 'k', 't', 'bogus')"
            )
        c.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
            "key, started_at) VALUES ('d1', 10, 0, 's', 'p', 'a', 'k', 't')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE attempts SET outcome = 'bogus' WHERE n = 10")


def test_empty_draft_id_is_rejected(tmp_path: Path) -> None:
    with open_store(env_for(tmp_path)) as store, pytest.raises(sqlite3.IntegrityError):
        insert_draft(store.conn, "")


@pytest.mark.parametrize(
    "column", ["ticket_labels", "fields", "overrides", "seed", "warnings", "sprint"]
)
def test_json_columns_must_hold_valid_json(tmp_path: Path, column: str) -> None:
    with open_store(env_for(tmp_path)) as store:
        # The seed is written once (migration 2), so every column is checked on INSERT.
        for draft_id, value in (("ok", "[1]"), ("bad", "{nope")):
            sql = (
                "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, "
                f"project, {column}) VALUES (?, 'ready', 'headless', 't', 't', 's', 'p', ?)"
            )
            if draft_id == "ok":
                store.conn.execute(sql, (draft_id, value))
            else:
                with pytest.raises(sqlite3.IntegrityError):
                    store.conn.execute(sql, (draft_id, value))


def normalized_schema(path: Path) -> dict[str, str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")
        return {f"{t}:{n}": "".join(sql.split()).lower() for t, n, sql in rows}
    finally:
        conn.close()


def test_frozen_v1_fixture_has_the_same_schema_as_migration_1(tmp_path: Path) -> None:
    fixture_db = tmp_path / "fixture.db"
    make_v1_fixture(fixture_db)
    with open_store(env_for(tmp_path), migrations=MIGRATIONS[:1]) as store:
        migrated = store.paths.db
        fresh = normalized_schema(migrated)
    assert normalized_schema(fixture_db) == fresh
    assert {"table:drafts", "table:attempts", "table:meta"} <= set(fresh)


# --- round 1: refusals leave the disk alone ---------------------------------------


def make_crashed_wal_db(paths: state.StatePaths, tmp_path: Path, version: int) -> None:
    """A WAL-mode database whose data is only in a left-behind -wal file."""
    src = tmp_path / "crash-src"
    src.mkdir()
    conn = sqlite3.connect(src / "state.db", isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.executescript(V1_FIXTURE.read_text())
    conn.execute("UPDATE meta SET value = ?", (str(version),))
    for suffix in ("", "-wal", "-shm"):
        shutil.copyfile(src / f"state.db{suffix}", Path(str(paths.db) + suffix))
    conn.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(paths.db) + suffix).chmod(0o640)


def snapshot(paths: state.StatePaths) -> dict[str, object]:
    out: dict[str, object] = {
        "root": mode_of(paths.root),
        "prompts": mode_of(paths.subdir("prompts")),
    }
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(paths.db) + suffix)
        out[suffix] = (mode_of(p), p.read_bytes()) if p.exists() else None
    return out


def test_newer_schema_refusal_changes_nothing_on_disk(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_crashed_wal_db(paths, tmp_path, len(MIGRATIONS) + 98)
    paths.root.chmod(0o750)
    paths.subdir("prompts").chmod(0o755)
    before = snapshot(paths)
    assert before["-wal"] is not None and before["-shm"] is not None
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.code == "schema_newer"
    after = snapshot(paths)
    assert after["root"] == before["root"] and after["prompts"] == before["prompts"]
    for key in ("", "-wal"):
        assert after[key] == before[key]
    assert after["-shm"] is not None


def test_newer_schema_refusal_with_missing_shm_creates_no_sidecar(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_crashed_wal_db(paths, tmp_path, len(MIGRATIONS) + 98)
    shm = Path(str(paths.db) + "-shm")
    shm.unlink()
    paths.root.chmod(0o750)
    before = snapshot(paths)
    assert before["-wal"] is not None and before["-shm"] is None
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.code == "schema_newer"
    assert snapshot(paths) == before
    assert not shm.exists()


def test_clean_newer_database_gets_no_sidecars_and_keeps_its_mode(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("UPDATE meta SET value = '99'")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    paths.db.chmod(0o644)
    assert not Path(str(paths.db) + "-wal").exists()
    with pytest.raises(StateError):
        open_store(env)
    assert mode_of(paths.db) == 0o644
    assert not Path(str(paths.db) + "-wal").exists()
    assert not Path(str(paths.db) + "-shm").exists()


def test_accepted_database_is_tightened_after_the_version_is_known(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    paths.db.chmod(0o644)
    paths.root.chmod(0o755)
    with open_store(env) as store:
        assert mode_of(store.paths.db) == 0o600
    assert mode_of(paths.root) == 0o700


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_hard_linked_sqlite_sidecar_is_refused(tmp_path: Path, suffix: str) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.link(victim, Path(str(paths.db) + suffix))
    with pytest.raises(StateError, match="hard link|not a regular file"):
        open_store(env)
    assert victim.read_text() == "keep"


def test_fifo_sidecar_is_refused(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    os.mkfifo(str(paths.db) + "-wal")
    with pytest.raises(StateError):
        open_store(env)


@pytest.mark.parametrize("on_call", [1, 2])
@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_swap_between_check_and_connect_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, on_call: int
) -> None:
    env = env_for(tmp_path)
    ensure_state_dir(env)
    victim = tmp_path / "victim.db"
    keep = sqlite3.connect(victim)
    keep.execute("CREATE TABLE precious (a)")
    keep.commit()
    keep.close()
    before = victim.read_bytes()
    real = state._refuse_unsafe_sidecars
    calls = {"n": 0}

    def swapping(db_path: Path) -> None:
        real(db_path)
        calls["n"] += 1
        if calls["n"] == on_call:
            if db_path.exists() or db_path.is_symlink():
                db_path.unlink()
            if kind == "symlink":
                db_path.symlink_to(victim)
            else:
                os.link(victim, db_path)

    monkeypatch.setattr(state, "_refuse_unsafe_sidecars", swapping)
    with pytest.raises(StateError):
        open_store(env)
    assert victim.read_bytes() == before
    assert not Path(str(victim) + "-wal").exists()
    assert not Path(str(victim) + "-journal").exists()


def test_swap_to_a_missing_external_target_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    victim = tmp_path / "does-not-exist.db"
    real = state._refuse_unsafe_sidecars
    calls = {"n": 0}

    def swapping(db_path: Path) -> None:
        real(db_path)
        calls["n"] += 1
        if calls["n"] == 2:
            db_path.unlink()
            db_path.symlink_to(victim)

    monkeypatch.setattr(state, "_refuse_unsafe_sidecars", swapping)
    with pytest.raises(StateError):
        open_store(env)
    assert not victim.exists()
    assert paths.db.is_symlink()


# --- round 1: modes, messages and paths -------------------------------------------


def test_unreadable_or_read_only_caller_owned_objects_are_repaired(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    os.close(open_state_file(paths.log, append=True))
    paths.log.chmod(0o400)
    paths.subdir("results").chmod(0o000)
    paths.root.chmod(0o000)
    ensure_state_dir(env)
    os.close(open_state_file(paths.log, append=True))
    assert mode_of(paths.root) == 0o700
    assert mode_of(paths.subdir("results")) == 0o700
    assert mode_of(paths.log) == 0o600


@pytest.mark.parametrize("mode", [0o400, 0o000])
def test_restrictive_database_mode_is_repaired_on_open(tmp_path: Path, mode: int) -> None:
    env = env_for(tmp_path)
    with open_store(env) as store:
        paths = store.paths
    paths.db.chmod(mode)
    with open_store(env) as store:
        insert_draft(store.conn, "d1")
    assert mode_of(paths.db) == 0o600


def test_only_a_symlink_is_described_as_a_symlink(tmp_path: Path) -> None:
    paths = ensure_state_dir(env_for(tmp_path))
    paths.log.mkdir()
    with pytest.raises(StateError) as plain:
        open_state_file(paths.log, append=True)
    assert "symlink" not in str(plain.value)
    paths.audit.symlink_to(tmp_path / "nowhere")
    with pytest.raises(StateError) as link:
        open_state_file(paths.audit, append=True)
    assert "symlink" in str(link.value)


def test_a_file_where_the_state_directory_belongs_is_not_called_a_symlink(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    parent = Path(env["XDG_STATE_HOME"])
    parent.mkdir(parents=True)
    (parent / "ticket-create").write_text("x")
    with pytest.raises(StateError) as info:
        ensure_state_dir(env)
    assert "symlink" not in str(info.value)


@pytest.mark.parametrize("umask", [0o000, 0o777])
def test_created_parents_are_0700_whatever_the_umask(tmp_path: Path, umask: int) -> None:
    base = tmp_path / "fresh" / "a" / "b"
    old = os.umask(umask)
    try:
        paths = ensure_state_dir({"XDG_STATE_HOME": str(base)})
        db = open_store({"XDG_STATE_HOME": str(base)})
        db.close()
    finally:
        os.umask(old)
    for d in (base, base.parent, base.parent.parent, paths.root, paths.subdir("tmp")):
        assert mode_of(d) == 0o700
    assert mode_of(paths.db) == 0o600


@pytest.mark.parametrize("var", ["XDG_STATE_HOME", "HOME"])
def test_nul_in_the_environment_path_is_a_state_error(tmp_path: Path, var: str) -> None:
    env = {var: str(tmp_path) + "/a\x00b"}
    with pytest.raises(StateError) as info:
        ensure_state_dir(env)
    assert info.value.exit_code == 1
    with pytest.raises(StateError):
        open_store(env)


def test_nul_in_a_state_file_path_is_a_state_error(tmp_path: Path) -> None:
    with pytest.raises(StateError):
        open_state_file(tmp_path / "a\x00b")


def test_version_zero_with_tables_is_a_clear_error(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("UPDATE meta SET value = '0'")
    conn.close()
    with pytest.raises(StateError, match="version 0") as info:
        open_store(env)
    assert info.value.exit_code == 1


def test_database_missing_a_table_of_its_version_is_damaged(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    make_v1_fixture(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None)
    conn.execute("DROP TABLE attempts")
    conn.close()
    with pytest.raises(StateError, match="attempts") as info:
        open_store(env)
    assert info.value.exit_code == 1


def test_every_migration_has_a_required_tables_entry() -> None:
    assert len(state._REQUIRED_TABLES) == len(MIGRATIONS)


def test_sqlite_text_is_never_echoed(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    paths.db.write_bytes(b"this is not a database " * 100)
    paths.db.chmod(0o600)
    with pytest.raises(StateError) as info:
        open_store(env)
    assert "file is not a database" not in str(info.value)
    assert str(info.value) == "state.db is corrupt or not a database"
