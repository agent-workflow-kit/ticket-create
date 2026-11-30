"""State directory and SQLite store: modes, refusals, migrations, concurrency."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from ticket_create import state
from ticket_create.state import (
    MIGRATIONS,
    StateError,
    ensure_state_dir,
    open_state_file,
    open_store,
    state_dir,
)

V1_FIXTURE = Path(__file__).parent / "fixtures" / "state-v1.sql"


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
                "dedupe_key, started_at) VALUES ('missing', 1, 0, 's', 'p', 'a', 'k', 't')"
            )
        insert_draft(c, "d1")
        c.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, "
            "dedupe_key, started_at) VALUES ('d1', 1, 0, 's', 'p', 'a', 'k', 't')"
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


@pytest.mark.parametrize("bad", ["", "abc", "-1", "1.5", "٣", "1 "])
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


def test_non_database_file_is_a_descriptive_error(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    paths = ensure_state_dir(env)
    paths.db.write_bytes(b"this is not a database " * 100)
    paths.db.chmod(0o600)
    with pytest.raises(StateError) as info:
        open_store(env)
    assert info.value.exit_code == 1
    assert "state.db" in str(info.value)


def test_foreign_sqlite_database_is_refused_untouched(tmp_path: Path) -> None:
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
