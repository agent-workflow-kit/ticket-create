"""Migration 4 (the links release, D-38): a rebuild of ``drafts`` that keeps every row.

The sequence is fixed by the design (interface: Upgrades): ``PRAGMA foreign_keys = OFF`` outside
the transaction, one ``BEGIN IMMEDIATE`` that creates ``drafts_new``, copies, drops, renames,
recreates the three triggers and runs ``PRAGMA foreign_key_check``, a commit only when that check
is clean, and enforcement restored in a ``finally``. A populated database is the test: dropping
``drafts`` with enforcement on would cascade-delete every attempt.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ticket_create import state
from ticket_create.state import MIGRATIONS, Rebuild, StateError, open_store

TRIGGERS = {
    "drafts_insert_never_replaces",
    "drafts_seed_is_written_once",
    "drafts_id_is_fixed",
    "attempts_are_append_only_update",
    "attempts_are_append_only_insert",
    "attempts_are_append_only_delete",
}


def env_for(tmp_path: Path) -> dict[str, str]:
    return {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "xdg-state")}


def populate(conn: sqlite3.Connection) -> None:
    for n in range(3):
        conn.execute(
            "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, "
            "title, generation, created_key, sprint) VALUES (?, 'created', 'headless', 'a', 'b', "
            "'s', 'P', ?, ?, 'P-1', '{\"step\":\"none\"}')",
            (f"d{n}", f"title {n} é", n),
        )
        for k in (1, 2):
            conn.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
                "started_at) VALUES (?, ?, ?, 's', 'P', ?, 'k', 't')",
                (f"d{n}", k, n, f"a{n}{k}"),
            )
    conn.execute("UPDATE attempts SET outcome = 'failed' WHERE attempt_id = 'a01'")


def snapshot(conn: sqlite3.Connection) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    drafts = conn.execute("SELECT * FROM drafts ORDER BY draft_id").fetchall()
    attempts = conn.execute("SELECT * FROM attempts ORDER BY draft_id, n").fetchall()
    return drafts, attempts


def v3_store(env: dict[str, str]) -> state.Store:
    store = open_store(env, migrations=MIGRATIONS[:3])
    populate(store.conn)
    return store


def test_migration_4_is_a_rebuild_and_the_earlier_ones_are_statement_lists() -> None:
    assert len(MIGRATIONS) == 4
    assert isinstance(MIGRATIONS[3], Rebuild)
    assert not any(isinstance(m, Rebuild) for m in MIGRATIONS[:3])
    assert len(state._REQUIRED_TABLES) == len(MIGRATIONS)


def test_a_populated_v3_database_keeps_every_draft_and_attempt(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env) as old:
        before_drafts, before_attempts = snapshot(old.conn)
    assert len(before_attempts) == 6
    with open_store(env) as store:
        assert store.version == 4
        drafts, attempts = snapshot(store.conn)
        assert attempts == before_attempts  # every attempt row equal: no cascade happened
        # the old columns are equal; the new one holds the default
        cols = [r[1] for r in store.conn.execute("PRAGMA table_info(drafts)")]
        assert cols[-1] == "links"
        assert [row[:-1] for row in drafts] == before_drafts
        assert {row[-1] for row in drafts} == {"[]"}
        assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_triggers_survive_and_still_work(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env):
        pass
    with open_store(env) as store:
        conn = store.conn
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert names == TRIGGERS
        with pytest.raises(sqlite3.IntegrityError):  # insert never replaces
            conn.execute(
                "INSERT OR REPLACE INTO drafts (draft_id, status, origin, created_at, updated_at, "
                "site, project) VALUES ('d0', 'ready', 'headless', 'a', 'b', 's', 'P')"
            )
        with pytest.raises(sqlite3.IntegrityError):  # the draft id is fixed
            conn.execute("UPDATE drafts SET draft_id = 'x' WHERE draft_id = 'd0'")
        with pytest.raises(sqlite3.IntegrityError):  # the seed is written once
            conn.execute("UPDATE drafts SET seed = '{\"type\":\"x\"}' WHERE draft_id = 'd0'")
        with pytest.raises(sqlite3.IntegrityError):  # attempts are append-only
            conn.execute("UPDATE attempts SET key = 'z' WHERE attempt_id = 'a02'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM attempts WHERE attempt_id = 'a02'")


def test_the_cascade_still_deletes_a_drafts_attempts_and_the_foreign_key_is_on(
    tmp_path: Path,
) -> None:
    env = env_for(tmp_path)
    with v3_store(env):
        pass
    with open_store(env) as store:
        conn = store.conn
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        conn.execute("DELETE FROM drafts WHERE draft_id = 'd1'")
        left = conn.execute("SELECT DISTINCT draft_id FROM attempts ORDER BY 1").fetchall()
        assert left == [("d0",), ("d2",)]
        with pytest.raises(sqlite3.IntegrityError):  # an attempt needs its draft
            conn.execute(
                "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
                "started_at) VALUES ('nope', 1, 0, 's', 'P', 'zz', 'k', 't')"
            )


def test_the_new_status_is_accepted_and_an_unknown_one_is_refused(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env) as store:
        conn = store.conn
        for status in ("links_failed", "sprint_failed"):
            conn.execute(
                "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, "
                f"project) VALUES ('{status}', '{status}', 'headless', 'a', 'b', 's', 'P')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, "
                "project) VALUES ('bad', 'links_done', 'headless', 'a', 'b', 's', 'P')"
            )


def test_a_failing_foreign_key_check_rolls_the_whole_migration_back(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env) as old:
        old.conn.execute("PRAGMA foreign_keys = OFF")
        old.conn.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
            "started_at) VALUES ('orphan', 1, 0, 's', 'P', 'orph', 'k', 't')"
        )
    with pytest.raises(StateError) as exc:
        open_store(env).close()
    assert exc.value.code == "internal"
    check = sqlite3.connect(str(state.state_dir(env) / "state.db"))
    try:
        assert check.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() == (
            "3",
        )
        cols = [r[1] for r in check.execute("PRAGMA table_info(drafts)")]
        assert "links" not in cols
        assert check.execute("SELECT count(*) FROM drafts").fetchone() == (3,)
        assert check.execute("SELECT count(*) FROM attempts").fetchone() == (7,)
        assert not check.execute("SELECT 1 FROM sqlite_master WHERE name = 'drafts_new'").fetchone()
    finally:
        check.close()


def test_an_interrupted_rebuild_rolls_back_and_enforcement_comes_back(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env) as old:
        before = snapshot(old.conn)
    broken = Rebuild((*state._V4.statements[:3], "SELECT * FROM no_such_table"))
    with pytest.raises(StateError) as exc:
        open_store(env, migrations=(*MIGRATIONS[:3], broken))
    assert exc.value.code == "internal"
    with open_store(env, migrations=MIGRATIONS[:3]) as again:
        assert again.version == 3
        assert snapshot(again.conn) == before  # nothing dropped, nothing renamed
        assert again.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not again.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'drafts_new'"
        ).fetchone()


def test_enforcement_is_on_in_the_connection_that_ran_the_rebuild(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env):
        pass
    with open_store(env) as store:
        assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert store.conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0


def test_a_fresh_install_ends_at_version_4_with_the_upgraded_schema(tmp_path: Path) -> None:
    def schema(path: Path) -> dict[str, str]:
        conn = sqlite3.connect(path)
        try:
            rows = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")
            return {f"{t}:{n}": "".join(sql.split()).lower() for t, n, sql in rows}
        finally:
            conn.close()

    env = env_for(tmp_path / "upgraded")
    with v3_store(env):
        pass
    with open_store(env) as up:
        upgraded = schema(up.paths.db)
    with open_store(env_for(tmp_path / "fresh")) as fresh:
        assert fresh.version == 4
        assert schema(fresh.paths.db) == upgraded


def test_a_version_4_database_is_newer_for_version_3_code(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with open_store(env):
        pass
    with pytest.raises(StateError) as exc:
        open_store(env, migrations=MIGRATIONS[:3])
    assert exc.value.code == "schema_newer"


def test_the_foreign_key_failure_names_state_db_and_the_manual_recovery(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    with v3_store(env) as old:
        old.conn.execute("PRAGMA foreign_keys = OFF")
        old.conn.execute(
            "INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, "
            "started_at) VALUES ('orphan', 1, 0, 's', 'P', 'orph', 'k', 't')"
        )
    with pytest.raises(StateError) as exc:
        open_store(env).close()
    assert exc.value.code == "internal"  # still fail-closed
    message = exc.value.message
    assert "foreign key" in message and "state.db" in message
    assert "nothing was changed" in message and "foreign_key_check" in message
