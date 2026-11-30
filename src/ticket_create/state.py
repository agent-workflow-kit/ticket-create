"""The private state directory and the SQLite store with its migrations.

Everything lives under ``$XDG_STATE_HOME/ticket-create/`` (else
``~/.local/state/ticket-create/``): directories mode 0700, files mode 0600. The
directory and every state file are opened ``O_NOFOLLOW`` and must be owned by the
caller; anything else is refused (exit 1 ``internal``). The database is SQLite in
WAL mode with a ``meta`` table that holds the schema version. Migrations are
additive and numbered; a database written by a newer tool exits 12
``schema_newer`` before anything is changed.

Error messages name a file by its leaf name only: the state path comes from the
environment and is never echoed.
"""

from __future__ import annotations

import os
import pwd
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

APP_DIR = "ticket-create"
DB_NAME = "state.db"
LOG_NAME = "log.jsonl"
AUDIT_NAME = "audit.jsonl"
SUBDIRS = ("prompts", "results", "tmp")

DIR_MODE = 0o700
FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 5000

_SIDECARS = ("-wal", "-shm", "-journal")

# Each migration is a tuple of statements; migration N (1-based) takes the
# database from version N-1 to N. Only additive changes: new tables, new
# nullable or defaulted columns, new indexes. Never edit a released entry.
Migration = tuple[str, ...]

_V1: Migration = (
    """
    CREATE TABLE drafts (
        draft_id TEXT PRIMARY KEY,
        status TEXT NOT NULL CHECK (status IN (
            'drafting', 'ready', 'failed', 'abandoned',
            'created', 'sprint_failed', 'unknown')),
        origin TEXT NOT NULL CHECK (origin IN ('interactive', 'headless')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        site TEXT NOT NULL,
        project TEXT NOT NULL,
        repo TEXT,
        type TEXT,
        title TEXT,
        body_md TEXT,
        parent TEXT,
        assignee TEXT,
        ticket_labels TEXT NOT NULL DEFAULT '[]',
        fields TEXT NOT NULL DEFAULT '{}',
        notes TEXT,
        overrides TEXT NOT NULL DEFAULT '[]',
        seed TEXT NOT NULL DEFAULT '{}',
        warnings TEXT NOT NULL DEFAULT '[]',
        agent_id TEXT,
        run_token TEXT,
        artifact_sha256 TEXT,
        artifact_size INTEGER,
        failure TEXT,
        generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
        created_key TEXT,
        created_url TEXT,
        sprint TEXT NOT NULL DEFAULT '{}'
    ) STRICT
    """,
    """
    CREATE TABLE attempts (
        draft_id TEXT NOT NULL REFERENCES drafts (draft_id) ON DELETE CASCADE,
        n INTEGER NOT NULL CHECK (n >= 1),
        generation INTEGER NOT NULL CHECK (generation >= 0),
        site TEXT NOT NULL,
        project TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        ticketctl_attempt_id TEXT,
        dedupe_key TEXT NOT NULL,
        plan_sha256 TEXT,
        body_sha256 TEXT,
        outcome TEXT NOT NULL DEFAULT 'unknown',
        code TEXT,
        key TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        PRIMARY KEY (draft_id, n)
    ) STRICT
    """,
)

MIGRATIONS: tuple[Migration, ...] = (_V1,)

SCHEMA_VERSION_KEY = "schema_version"


class StateError(Exception):
    """A state directory or database problem.

    ``code`` and ``exit_code`` follow the interface's exit table: exit 12
    ``schema_newer`` and ``unavailable``, exit 1 ``internal`` for the rest.
    """

    def __init__(self, code: str, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.message = message


def _internal(message: str) -> StateError:
    return StateError("internal", 1, message)


@dataclass(frozen=True)
class StatePaths:
    """The resolved locations inside the state directory."""

    root: Path

    @property
    def db(self) -> Path:
        return self.root / DB_NAME

    @property
    def log(self) -> Path:
        return self.root / LOG_NAME

    @property
    def audit(self) -> Path:
        return self.root / AUDIT_NAME

    def subdir(self, name: str) -> Path:
        if name not in SUBDIRS:
            raise ValueError(f"unknown state subdirectory: {name!r}")
        return self.root / name


def state_dir(env: Mapping[str, str]) -> Path:
    """``$XDG_STATE_HOME/ticket-create``, else ``~/.local/state/ticket-create``.

    A relative ``XDG_STATE_HOME`` or ``HOME`` is ignored (it would resolve
    against the current directory).
    """
    xdg = env.get("XDG_STATE_HOME")
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / APP_DIR
    home = env.get("HOME")
    if not home or not os.path.isabs(home):
        try:
            home = pwd.getpwuid(os.geteuid()).pw_dir
        except KeyError:
            raise _internal("cannot find the home directory for the state directory") from None
    return Path(home) / ".local" / "state" / APP_DIR


def _check_fd(fd: int, name: str, *, directory: bool) -> None:
    """The open descriptor is the right kind, owned by the caller, and mode 0700/0600."""
    st = os.fstat(fd)
    if st.st_uid != os.geteuid():
        raise _internal(f"{name} is not owned by the current user")
    if directory:
        if not stat.S_ISDIR(st.st_mode):
            raise _internal(f"{name} is not a directory")
        want = DIR_MODE
    else:
        if not stat.S_ISREG(st.st_mode):
            raise _internal(f"{name} is not a regular file")
        if st.st_nlink != 1:
            raise _internal(f"{name} has more than one hard link")
        want = FILE_MODE
    if stat.S_IMODE(st.st_mode) != want:
        os.fchmod(fd, want)  # tighten what the caller owns; never widen


def _open_dir(path: Path, name: str, *, create: bool) -> None:
    if create:
        try:
            os.mkdir(path, DIR_MODE)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _internal(f"cannot create {name}: {exc.strerror}") from None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise _internal(f"cannot open {name} (a symlink is refused): {exc.strerror}") from None
    try:
        _check_fd(fd, name, directory=True)
    except OSError as exc:
        raise _internal(f"cannot secure {name}: {exc.strerror}") from None
    finally:
        os.close(fd)


def ensure_state_dir(env: Mapping[str, str] | None = None) -> StatePaths:
    """Create (or verify) the state directory and its subdirectories.

    Missing parent directories are created with the default mode; the
    ``ticket-create`` directory and its subdirectories are 0700, owned by the
    caller and never a symlink. A looser mode on a directory the caller owns is
    tightened; anything else is refused.
    """
    root = state_dir(os.environ if env is None else env)
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _internal(f"cannot create the state parent directory: {exc.strerror}") from None
    _open_dir(root, APP_DIR, create=True)
    for sub in SUBDIRS:
        _open_dir(root / sub, sub, create=True)
    return StatePaths(root)


def open_state_file(path: Path, *, append: bool = False) -> int:
    """Open (creating at 0600) a state file and return its descriptor.

    ``O_NOFOLLOW`` refuses a symlink; the descriptor must be a regular file with
    one link, owned by the caller. The caller closes the descriptor.
    """
    name = path.name
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if append:
        flags |= os.O_APPEND
    try:
        fd = os.open(path, flags, FILE_MODE)
    except OSError as exc:
        raise _internal(f"cannot open {name} (a symlink is refused): {exc.strerror}") from None
    try:
        _check_fd(fd, name, directory=False)
    except StateError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise _internal(f"cannot secure {name}: {exc.strerror}") from None
    return fd


def _refuse_symlinked_sidecars(db_path: Path) -> None:
    """SQLite follows symlinks for its journal files; refuse them first."""
    for suffix in _SIDECARS:
        side = Path(str(db_path) + suffix)
        try:
            st = os.lstat(side)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _internal(f"cannot inspect {side.name}: {exc.strerror}") from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise _internal(f"{side.name} is not a regular file owned by the current user")


class Store:
    """An open, migrated state database.

    ``conn`` is in autocommit mode (``isolation_level=None``): callers open
    transactions explicitly with ``BEGIN IMMEDIATE`` and pass values as
    parameters, never formatted into SQL.
    """

    def __init__(self, conn: sqlite3.Connection, paths: StatePaths, version: int) -> None:
        self.conn = conn
        self.paths = paths
        self.version = version

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _read_version(conn: sqlite3.Connection) -> int:
    """The stored schema version; 0 for a database with no ``meta`` table."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if has_meta is None:
        has_any = conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        if has_any is not None:
            raise _internal("state.db is not a ticket-create database (no meta table)")
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (SCHEMA_VERSION_KEY,)).fetchone()
    if row is None:
        # An empty meta table is a fresh database inside its first migration.
        others = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND name != 'meta'"
        ).fetchone()
        if others is None:
            return 0
        raise _internal("state.db has no schema version")
    value = row[0]
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise _internal("state.db has an invalid schema version")
    return int(value)


def _newer(found: int, supported: int) -> StateError:
    return StateError(
        "schema_newer",
        12,
        f"state.db has schema version {found}, but this ticket-create supports up to "
        f"{supported}; upgrade ticket-create",
    )


def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS) -> int:
    """Bring ``conn``'s database to the latest version and return it.

    A newer database raises ``schema_newer`` before any write. Each pending
    migration runs with the new version in one ``BEGIN IMMEDIATE`` transaction;
    the version is read again inside it, so two processes opening a fresh
    database at once apply each migration exactly once.
    """
    latest = len(migrations)
    version = _read_version(conn)
    if version > latest:
        raise _newer(version, latest)
    if version == latest:
        return version
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        version = _read_version(conn)
        if version > latest:
            raise _newer(version, latest)
        for number in range(version + 1, latest + 1):
            for statement in migrations[number - 1]:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION_KEY, str(number)),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return latest


def _configure(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA trusted_schema = OFF")


def open_store(
    env: Mapping[str, str] | None = None,
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> Store:
    """Create the state directory, open ``state.db`` and migrate it."""
    paths = ensure_state_dir(env)
    fd = open_state_file(paths.db)
    os.close(fd)
    _refuse_symlinked_sidecars(paths.db)
    conn = sqlite3.connect(paths.db, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        _configure(conn)
        version = _read_version(conn)  # refuses a foreign file; no write yet
        if version > len(migrations):
            raise _newer(version, len(migrations))
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise _internal("state.db cannot use WAL mode")
        version = migrate(conn, migrations)
    except StateError:
        conn.close()
        raise
    except sqlite3.OperationalError as exc:
        conn.close()
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            raise StateError("unavailable", 12, "state.db is busy; retry later") from None
        raise _internal(f"state.db cannot be used: {exc}") from None
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise _internal(f"state.db is corrupt or not a database: {exc}") from None
    except BaseException:
        conn.close()
        raise
    return Store(conn, paths, version)
