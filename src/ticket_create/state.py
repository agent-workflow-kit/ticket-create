"""The private state directory and the SQLite store with its migrations.

Everything lives under ``$XDG_STATE_HOME/ticket-create/`` (else
``~/.local/state/ticket-create/``): directories mode 0700, files mode 0600. The
directory and every state file are opened ``O_NOFOLLOW`` and must be owned by the
caller; anything else is refused (exit 1 ``internal``). The database is SQLite in
WAL mode with a ``meta`` table that holds the schema version. Migrations are
additive and numbered; a database written by a newer tool exits 12
``schema_newer`` and nothing on disk is changed: the version is read through a
read-only connection before any mode is tightened or any read-write connection
(which would checkpoint and delete a left-behind WAL) is opened. A -wal without
a -shm (a crash) is probed with ``immutable=1`` when the -wal is empty, else on
a private temporary copy; only when database plus -wal exceed 16 MB is the
plain read-only open used, which may recreate the -shm (main file and -wal stay
unchanged).

One monotonic deadline (``BUSY_TIMEOUT_MS`` from the start of ``open_store``)
bounds every wait of an open; past it the open exits 12 ``unavailable``.

Error messages name a file by its leaf name only: the state path comes from the
environment and is never echoed, and SQLite's own error text is never copied.
"""

from __future__ import annotations

import errno
import os
import pwd
import shutil
import sqlite3
import stat
import tempfile
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

APP_DIR = "ticket-create"
DB_NAME = "state.db"
LOG_NAME = "log.jsonl"
AUDIT_NAME = "audit.jsonl"
SUBDIRS = ("prompts", "results", "tmp")

DIR_MODE = 0o700
FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 5000

_SIDECARS = ("-wal", "-shm", "-journal")
_POLL_SECONDS = 0.02
_VERSION_MAX_DIGITS = 9
_PROBE_COPY_MAX = 16 * 1024 * 1024
_EXCERPT_CHARS = 12

# Each migration is a tuple of statements; migration N (1-based) takes the
# database from version N-1 to N. Only additive changes: new tables, new
# nullable or defaulted columns, new indexes. Never edit a released entry.


@dataclass(frozen=True)
class Rebuild:
    """A migration that rebuilds a table (migration 4, D-38).

    The runner switches ``PRAGMA foreign_keys`` off before ``BEGIN IMMEDIATE`` (the pragma does
    nothing inside a transaction, and dropping a parent table with enforcement on would
    cascade-delete its children), runs ``statements`` and ``PRAGMA foreign_key_check`` inside the
    one transaction, commits only when the check finds no row, and switches enforcement back on
    in a ``finally``, after a commit and after a rollback alike.
    """

    statements: tuple[str, ...]


Migration = tuple[str, ...] | Rebuild

_V1: Migration = (
    """
    CREATE TABLE drafts (
        draft_id TEXT PRIMARY KEY CHECK (length(draft_id) > 0),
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
        ticket_labels TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(ticket_labels)),
        fields TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(fields)),
        notes TEXT,
        overrides TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(overrides)),
        seed TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(seed)),
        warnings TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(warnings)),
        agent_id TEXT,
        run_token TEXT,
        artifact_sha256 TEXT,
        artifact_size INTEGER,
        failure TEXT,
        generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
        created_key TEXT,
        created_url TEXT,
        sprint TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(sprint))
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
        key TEXT NOT NULL,
        plan_sha256 TEXT,
        body_sha256 TEXT,
        outcome TEXT NOT NULL DEFAULT 'unknown'
            CHECK (outcome IN ('unknown', 'created', 'reused', 'failed')),
        ticket_key TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        PRIMARY KEY (draft_id, n)
    ) STRICT
    """,
)

# Migration 2: the rules the draft store relies on, enforced by the database so no
# code path can break them. Attempts are append-only: a row changes only when
# its ``unknown`` outcome is overwritten (outcome, ticket_key,
# ticketctl_attempt_id and ended_at; the identity columns never change) and is
# deleted only with its draft. A draft's seed is written with the row and never
# changed, and a draft id is never renamed. The insert triggers also close
# INSERT OR REPLACE and REPLACE INTO (SQLite runs BEFORE INSERT triggers before it
# resolves a conflict, so a replace would otherwise delete the old row, and with it
# the draft's resolved attempts through the cascade). An attempt is born unresolved;
# while it is unknown it may only be overwritten as a whole (outcome moves with the
# answer), and created and reused carry a ticket key.
_V2: Migration = (
    """
    CREATE TRIGGER attempts_are_append_only_update
    BEFORE UPDATE ON attempts
    WHEN OLD.outcome != 'unknown'
        OR (NEW.outcome = 'unknown' AND (
            NEW.ticket_key IS NOT OLD.ticket_key
            OR NEW.ended_at IS NOT OLD.ended_at
            OR NEW.ticketctl_attempt_id IS NOT OLD.ticketctl_attempt_id))
        OR (NEW.outcome IN ('created', 'reused') AND NEW.ticket_key IS NULL)
        OR NEW.draft_id IS NOT OLD.draft_id
        OR NEW.n IS NOT OLD.n
        OR NEW.generation IS NOT OLD.generation
        OR NEW.site IS NOT OLD.site
        OR NEW.project IS NOT OLD.project
        OR NEW.attempt_id IS NOT OLD.attempt_id
        OR NEW.key IS NOT OLD.key
        OR NEW.plan_sha256 IS NOT OLD.plan_sha256
        OR NEW.body_sha256 IS NOT OLD.body_sha256
        OR NEW.started_at IS NOT OLD.started_at
    BEGIN
        SELECT RAISE(ABORT, 'attempts are append-only');
    END
    """,
    """
    CREATE TRIGGER attempts_are_append_only_insert
    BEFORE INSERT ON attempts
    WHEN NEW.outcome != 'unknown'
        OR NEW.ticket_key IS NOT NULL
        OR NEW.ended_at IS NOT NULL
        OR EXISTS (SELECT 1 FROM attempts WHERE draft_id = NEW.draft_id AND n = NEW.n)
    BEGIN
        SELECT RAISE(ABORT, 'attempts are append-only');
    END
    """,
    """
    CREATE TRIGGER drafts_insert_never_replaces
    BEFORE INSERT ON drafts
    WHEN EXISTS (SELECT 1 FROM drafts WHERE draft_id = NEW.draft_id)
    BEGIN
        SELECT RAISE(ABORT, 'a draft is never replaced');
    END
    """,
    """
    CREATE TRIGGER attempts_are_append_only_delete
    BEFORE DELETE ON attempts
    WHEN EXISTS (SELECT 1 FROM drafts WHERE draft_id = OLD.draft_id)
    BEGIN
        SELECT RAISE(ABORT, 'attempts are append-only');
    END
    """,
    """
    CREATE TRIGGER drafts_seed_is_written_once
    BEFORE UPDATE OF seed ON drafts
    WHEN NEW.seed IS NOT OLD.seed
    BEGIN
        SELECT RAISE(ABORT, 'the seed is written once');
    END
    """,
    """
    CREATE TRIGGER drafts_id_is_fixed
    BEFORE UPDATE OF draft_id ON drafts
    WHEN NEW.draft_id IS NOT OLD.draft_id
    BEGIN
        SELECT RAISE(ABORT, 'the draft id never changes');
    END
    """,
)

# Migration 3: the per-draft lease (``ticket_create.lease``). One row per held lease; no
# foreign key to ``drafts`` because a new draft's lease is taken before its row exists.
# ``start_time`` is the holder's process start identity ('' when it could not be read),
# ``expires_at`` is wall-clock seconds, ``token`` is 128 random bits as 32 lowercase hex.
_V3: Migration = (
    """
    CREATE TABLE lease (
        draft_id TEXT PRIMARY KEY CHECK (length(draft_id) > 0),
        pid INTEGER NOT NULL CHECK (pid > 0),
        start_time TEXT NOT NULL,
        token TEXT NOT NULL CHECK (length(token) = 32 AND token NOT GLOB '*[^0-9a-f]*'),
        expires_at REAL NOT NULL
    ) STRICT
    """,
)

_DRAFT_COLUMNS_V3 = (
    "draft_id, status, origin, created_at, updated_at, site, project, repo, type, title, "
    "body_md, parent, assignee, ticket_labels, fields, notes, overrides, seed, warnings, "
    "agent_id, run_token, artifact_sha256, artifact_size, failure, generation, created_key, "
    "created_url, sprint"
)

# Migration 4 (the links release, D-38): the status check gains ``links_failed`` and the table
# gains ``links``. SQLite cannot widen a CHECK, so ``drafts`` is rebuilt: create ``drafts_new``,
# copy every row, drop ``drafts``, rename, recreate the three ``drafts`` triggers. Renaming with
# the attempts triggers in place needs ``legacy_alter_table`` (the schema check of a rename
# refuses a trigger that names the dropped table); the foreign key of ``attempts`` names
# ``drafts`` and so stays valid by name.
_V4 = Rebuild(
    (
        """
        CREATE TABLE drafts_new (
            draft_id TEXT PRIMARY KEY CHECK (length(draft_id) > 0),
            status TEXT NOT NULL CHECK (status IN (
                'drafting', 'ready', 'failed', 'abandoned',
                'created', 'sprint_failed', 'links_failed', 'unknown')),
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
            ticket_labels TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(ticket_labels)),
            fields TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(fields)),
            notes TEXT,
            overrides TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(overrides)),
            seed TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(seed)),
            warnings TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(warnings)),
            agent_id TEXT,
            run_token TEXT,
            artifact_sha256 TEXT,
            artifact_size INTEGER,
            failure TEXT,
            generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
            created_key TEXT,
            created_url TEXT,
            sprint TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(sprint)),
            links TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(links))
        ) STRICT
        """,
        f"INSERT INTO drafts_new ({_DRAFT_COLUMNS_V3}) SELECT {_DRAFT_COLUMNS_V3} FROM drafts",  # noqa: S608
        "DROP TABLE drafts",
        "PRAGMA legacy_alter_table = ON",
        "ALTER TABLE drafts_new RENAME TO drafts",
        "PRAGMA legacy_alter_table = OFF",
        """
        CREATE TRIGGER drafts_insert_never_replaces
        BEFORE INSERT ON drafts
        WHEN EXISTS (SELECT 1 FROM drafts WHERE draft_id = NEW.draft_id)
        BEGIN
            SELECT RAISE(ABORT, 'a draft is never replaced');
        END
        """,
        """
        CREATE TRIGGER drafts_seed_is_written_once
        BEFORE UPDATE OF seed ON drafts
        WHEN NEW.seed IS NOT OLD.seed
        BEGIN
            SELECT RAISE(ABORT, 'the seed is written once');
        END
        """,
        """
        CREATE TRIGGER drafts_id_is_fixed
        BEFORE UPDATE OF draft_id ON drafts
        WHEN NEW.draft_id IS NOT OLD.draft_id
        BEGIN
            SELECT RAISE(ABORT, 'the draft id never changes');
        END
        """,
    )
)

MIGRATIONS: tuple[Migration, ...] = (_V1, _V2, _V3, _V4)

# The tables a database at version N must hold (cumulative). One entry per
# migration; a test keeps the two tuples the same length.
_REQUIRED_TABLES: tuple[frozenset[str], ...] = (
    frozenset({"meta", "drafts", "attempts"}),
    frozenset({"meta", "drafts", "attempts"}),
    frozenset({"meta", "drafts", "attempts", "lease"}),
    frozenset({"meta", "drafts", "attempts", "lease"}),
)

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


def _busy() -> StateError:
    return StateError("unavailable", 12, "state.db is busy; retry later")


class _NotReady(Exception):
    """Tables without a schema version: foreign, or a bootstrap not finished yet."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _Deadline:
    """One monotonic budget for everything an open waits for."""

    def __init__(self, milliseconds: int) -> None:
        self._end = time.monotonic() + milliseconds / 1000

    def remaining(self) -> float:
        return self._end - time.monotonic()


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


def _check_fd(fd: int, name: str, *, directory: bool, tighten: bool = True) -> None:
    """The open descriptor is the right kind and owned by the caller.

    With ``tighten`` the mode of what the caller owns is set to exactly 0700
    (directory) or 0600 (file), whether that is looser or stricter than it was.
    """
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
    if tighten and stat.S_IMODE(st.st_mode) != want:
        os.fchmod(fd, want)


def _repair_mode(path: Path, *, directory: bool) -> bool:
    """chmod a caller-owned plain file or directory that its own mode locks out."""
    try:
        st = os.lstat(path)
        kind_ok = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
        if not kind_ok or st.st_uid != os.geteuid():
            return False
        os.chmod(path, DIR_MODE if directory else FILE_MODE)
    except (OSError, ValueError):
        return False
    return True


def _open_fd(path: Path, name: str, flags: int, *, directory: bool) -> int:
    """``os.open`` with the state module's refusals and one repair of a locked-out mode."""
    for attempt in (0, 1):
        try:
            return os.open(path, flags, FILE_MODE)
        except ValueError:
            raise _internal(f"cannot open {name}: invalid path") from None
        except OSError as exc:
            if (
                exc.errno == errno.EACCES
                and attempt == 0
                and _repair_mode(path, directory=directory)
            ):
                continue
            if exc.errno == errno.ELOOP or (exc.errno == errno.ENOTDIR and path.is_symlink()):
                raise _internal(f"cannot open {name} (a symlink is refused)") from None
            raise _internal(f"cannot open {name}: {exc.strerror}") from None
    raise AssertionError("unreachable")  # pragma: no cover


def _make_parents(path: Path) -> None:
    """Create missing ancestors of ``path`` at exactly 0700, whatever the umask."""
    missing: list[Path] = []
    here = path
    while not os.path.isdir(here) and here != here.parent:
        missing.append(here)
        here = here.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, DIR_MODE)
        except FileExistsError:
            continue
        except (OSError, ValueError) as exc:
            detail = getattr(exc, "strerror", None) or "invalid path"
            raise _internal(f"cannot create the state parent directory: {detail}") from None
        try:
            os.chmod(directory, DIR_MODE)  # mkdir's mode is masked by the umask
        except OSError as exc:
            raise _internal(f"cannot create the state parent directory: {exc.strerror}") from None


def _open_dir(path: Path, name: str, *, create: bool, tighten: bool) -> None:
    if create:
        try:
            os.mkdir(path, DIR_MODE)
        except FileExistsError:
            pass
        except (OSError, ValueError) as exc:
            detail = getattr(exc, "strerror", None) or "invalid path"
            raise _internal(f"cannot create {name}: {detail}") from None
        else:
            try:
                os.chmod(path, DIR_MODE)  # mkdir's mode is masked by the umask
            except OSError as exc:
                raise _internal(f"cannot create {name}: {exc.strerror}") from None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = _open_fd(path, name, flags, directory=True)
    try:
        _check_fd(fd, name, directory=True, tighten=tighten)
    except OSError as exc:
        raise _internal(f"cannot secure {name}: {exc.strerror}") from None
    finally:
        os.close(fd)


def _ensure(env: Mapping[str, str] | None, *, tighten: bool) -> StatePaths:
    root = state_dir(os.environ if env is None else env)
    _make_parents(root.parent)
    _open_dir(root, APP_DIR, create=True, tighten=tighten)
    for sub in SUBDIRS:
        _open_dir(root / sub, sub, create=True, tighten=tighten)
    return StatePaths(root)


def ensure_state_dir(env: Mapping[str, str] | None = None) -> StatePaths:
    """Create (or verify) the state directory and its subdirectories.

    Missing parent directories are created at 0700 whatever the umask; the
    ``ticket-create`` directory and its subdirectories are 0700, owned by the
    caller and never a symlink. A different mode on a directory the caller owns
    is set to exactly 0700; anything else is refused.
    """
    return _ensure(env, tighten=True)


def open_state_file(path: Path, *, append: bool = False) -> int:
    """Open (creating at 0600) a state file and return its descriptor.

    ``O_NOFOLLOW`` refuses a symlink; the descriptor must be a regular file with
    one link, owned by the caller, and its mode is set to exactly 0600. The
    caller closes the descriptor.
    """
    name = path.name
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if append:
        flags |= os.O_APPEND
    fd = _open_fd(path, name, flags, directory=False)
    try:
        _check_fd(fd, name, directory=False)
    except StateError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise _internal(f"cannot secure {name}: {exc.strerror}") from None
    return fd


def _inspect_db(path: Path) -> tuple[int, int]:
    """Check ``state.db`` without changing it; return its ``(st_dev, st_ino)``.

    A missing file is created at 0600. An existing one is only opened read-only and
    checked (regular, owned by the caller, one link): its mode is tightened later,
    once the schema version is known to be acceptable.
    """
    name = path.name
    try:
        os.lstat(path)
    except FileNotFoundError:
        fd = open_state_file(path)
    except (OSError, ValueError):
        raise _internal(f"cannot inspect {name}") from None
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        fd = _open_fd(path, name, flags, directory=False)
        try:
            _check_fd(fd, name, directory=False, tighten=False)
        except StateError:
            os.close(fd)
            raise
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    return (st.st_dev, st.st_ino)


def _refuse_unsafe_sidecars(db_path: Path) -> None:
    """SQLite follows links for its journal files; refuse anything but a plain own file."""
    for suffix in _SIDECARS:
        side = Path(str(db_path) + suffix)
        try:
            st = os.lstat(side)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise _internal(f"cannot inspect {side.name}") from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise _internal(f"{side.name} is not a regular file owned by the current user")
        if st.st_nlink != 1:
            raise _internal(f"{side.name} has more than one hard link")


def _verify_identity(path: Path, ident: tuple[int, int]) -> None:
    """After a connect, the path is still the checked, singly linked regular file."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        raise _internal(f"{path.name} changed while it was being opened") from None
    if (
        not stat.S_ISREG(st.st_mode)
        or (st.st_dev, st.st_ino) != ident
        or st.st_nlink != 1
        or st.st_uid != os.geteuid()
    ):
        raise _internal(f"{path.name} changed while it was being opened")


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


class _Snapshot(NamedTuple):
    version: int
    tables: frozenset[str]


def _is_version_text(value: str) -> bool:
    """ASCII digits only, no sign, space or leading zero, at most nine of them."""
    return (
        value.isascii()
        and value.isdigit()
        and len(value) <= _VERSION_MAX_DIGITS
        and (value == "0" or not value.startswith("0"))
    )


def _parse_version(value: object) -> int:
    if not isinstance(value, str) or not _is_version_text(value):
        shown = value[:_EXCERPT_CHARS] if isinstance(value, str) else type(value).__name__
        raise _internal(f"state.db has an invalid schema version ({shown!a})")
    return int(value)


def _read_version(conn: sqlite3.Connection, *, own_transaction: bool = True) -> _Snapshot:
    """The stored schema version and the table names, read in one snapshot.

    Version 0 is a database with no tables at all (or an empty ``meta``). Tables
    without a schema version raise ``_NotReady``: another process may still be
    bootstrapping, so the caller retries until its deadline. ``own_transaction``
    is false inside a transaction the caller already holds.
    """
    if own_transaction:
        conn.execute("BEGIN")
    try:
        objects = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
        user = {name for _, name in objects if not name.startswith("sqlite_")}
        tables = frozenset(name for kind, name in objects if kind == "table")
        if "meta" not in tables:
            if user:
                raise _NotReady("state.db is not a ticket-create database (no meta table)")
            return _Snapshot(0, tables)
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (SCHEMA_VERSION_KEY,)).fetchone()
        others = user - {"meta"}
        if row is None:
            if others:
                raise _NotReady("state.db has no schema version")
            return _Snapshot(0, tables)
        version = _parse_version(row[0])
        if version == 0 and others:
            raise _internal("state.db records schema version 0 but already holds tables")
        return _Snapshot(version, tables)
    finally:
        if own_transaction and conn.in_transaction:
            conn.execute("COMMIT")


def _newer(found: int, supported: int) -> StateError:
    return StateError(
        "schema_newer",
        12,
        f"state.db has schema version {found}, but this ticket-create supports up to "
        f"{supported}; upgrade ticket-create",
    )


def _require_tables(snap: _Snapshot) -> None:
    if snap.version < 1:
        return
    required = _REQUIRED_TABLES[min(snap.version, len(_REQUIRED_TABLES)) - 1]
    missing = sorted(required - snap.tables)
    if missing:
        raise _internal(f"state.db is damaged: table {missing[0]} is missing")


def _budget(conn: sqlite3.Connection, deadline: _Deadline | None) -> None:
    """Set SQLite's busy wait to what is left of the deadline; past it, unavailable."""
    if deadline is None:
        return
    left = deadline.remaining()
    if left <= 0:
        raise _busy()
    conn.execute(f"PRAGMA busy_timeout = {max(1, int(left * 1000))}")


def _is_busy(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def migrate(
    conn: sqlite3.Connection,
    migrations: Sequence[Migration] = MIGRATIONS,
    *,
    deadline: _Deadline | None = None,
) -> int:
    """Bring ``conn``'s database to the latest version and return it.

    A newer database raises ``schema_newer`` before any write. Each pending
    migration runs with the new version in one ``BEGIN IMMEDIATE`` transaction;
    the version is read again inside it, so two processes opening a fresh
    database at once apply each migration exactly once.
    """
    latest = len(migrations)
    _budget(conn, deadline)
    try:
        version = _read_version(conn).version
    except _NotReady as exc:
        raise _internal(exc.message) from None
    if version > latest:
        raise _newer(version, latest)
    if version == latest:
        return version
    rebuild = any(isinstance(m, Rebuild) for m in migrations[version:latest])
    _budget(conn, deadline)
    if rebuild:
        # Outside the transaction: the pragma is a no-op inside one, and dropping `drafts` with
        # enforcement on would cascade-delete every attempt.
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        _run_pending(conn, migrations, latest)
    finally:
        if rebuild:
            try:
                conn.execute("PRAGMA legacy_alter_table = OFF")
            finally:
                conn.execute("PRAGMA foreign_keys = ON")
    return latest


def _run_pending(conn: sqlite3.Connection, migrations: Sequence[Migration], latest: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        try:
            version = _read_version(conn, own_transaction=False).version
        except _NotReady as exc:
            raise _internal(exc.message) from None
        if version > latest:
            raise _newer(version, latest)
        for number in range(version + 1, latest + 1):
            migration = migrations[number - 1]
            statements = migration.statements if isinstance(migration, Rebuild) else migration
            for statement in statements:
                conn.execute(statement)
            if isinstance(migration, Rebuild):
                broken = conn.execute("PRAGMA foreign_key_check").fetchall()
                if broken:  # commit only a clean rebuild: the rollback below undoes all of it
                    raise _internal(
                        "the foreign key check of state.db failed after the migration rebuild; "
                        "nothing was changed. Restore a backup of state.db, or remove the rows "
                        "that PRAGMA foreign_key_check lists with the sqlite3 tool, then run "
                        "the command again"
                    )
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


def _connect(
    path: Path, ident: tuple[int, int], kind: str, deadline: _Deadline
) -> sqlite3.Connection:
    """Open ``path`` through SQLite and confirm it is still the file that was checked.

    ``kind`` is ``rw`` (``mode=rw``, never creates), ``ro`` or ``immutable`` (a
    read-only open that takes no locks and creates no -shm/-wal; used when no
    sidecar exists or the -wal is empty and the -shm missing).
    SQLite opens by path and this build's URI has no no-follow switch, so the
    identity is compared right after the connect and before any statement
    runs: a swap in the window before the connect is refused with the
    target untouched (a read-write open of a swapped-in link to a missing file is
    refused by ``mode=rw``). A swap in the few microseconds between the connect and
    the comparison is not closed; it cannot happen without the caller's own write
    access to the state directory.
    """
    left = deadline.remaining()
    if left <= 0:
        raise _busy()
    query = {"rw": "mode=rw", "ro": "mode=ro", "immutable": "mode=ro&immutable=1"}[kind]
    quoted = urllib.parse.quote_from_bytes(os.fsencode(path))
    conn = sqlite3.connect(f"file:{quoted}?{query}", uri=True, isolation_level=None, timeout=left)
    try:
        _verify_identity(path, ident)
    except BaseException:
        conn.close()
        raise
    return conn


def _probe_without_shm(
    db_path: Path, ident: tuple[int, int], deadline: _Deadline
) -> tuple[sqlite3.Connection, str | None]:
    """A read-only connection for a database with a -wal but no -shm, creating no file there.

    SQLite recreates a missing -shm even for ``mode=ro``. An empty -wal holds no
    frames, so ``immutable=1`` reads the main file exactly. A non-empty -wal is
    read from a private copy of the database and its -wal in a fresh 0700
    directory (returned for the caller to delete). Above ``_PROBE_COPY_MAX`` bytes
    nothing is copied and the plain read-only open is used, which may recreate
    the -shm (documented exception; the main file and -wal stay unchanged).
    """
    wal = Path(str(db_path) + "-wal")
    try:
        wal_size = os.lstat(wal).st_size
        db_size = os.lstat(db_path).st_size
    except (OSError, ValueError):
        raise _internal("cannot inspect state.db") from None
    if wal_size == 0:
        return _connect(db_path, ident, "immutable", deadline), None
    if wal_size + db_size > _PROBE_COPY_MAX:
        return _connect(db_path, ident, "ro", deadline), None
    scratch = tempfile.mkdtemp(prefix="ticket-create-probe-")
    try:
        copy = Path(scratch) / DB_NAME
        shutil.copyfile(db_path, copy)
        shutil.copyfile(wal, str(copy) + "-wal")
        _verify_identity(db_path, ident)
        left = deadline.remaining()
        if left <= 0:
            raise _busy()
        quoted = urllib.parse.quote_from_bytes(os.fsencode(copy))
        conn = sqlite3.connect(
            f"file:{quoted}?mode=ro", uri=True, isolation_level=None, timeout=left
        )
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return conn, scratch


def _precheck(db_path: Path, ident: tuple[int, int], latest: int, deadline: _Deadline) -> None:
    """Read the version through a read-only connection; refuse before anything changes."""
    wal = str(db_path) + "-wal"
    shm = str(db_path) + "-shm"
    scratch: str | None = None
    if os.path.lexists(wal) and not os.path.lexists(shm):
        # A crashed WAL database: a read-only open would create the -shm.
        conn, scratch = _probe_without_shm(db_path, ident, deadline)
    else:
        sidecar = os.path.lexists(wal) or os.path.lexists(shm)
        conn = _connect(db_path, ident, "ro" if sidecar else "immutable", deadline)
    try:
        while True:
            if deadline.remaining() > 0:
                _budget(conn, deadline)
            try:
                snap = _read_version(conn)
            except _NotReady as exc:
                if deadline.remaining() <= 0:
                    raise _internal(exc.message) from None
                time.sleep(max(0.0, min(_POLL_SECONDS, deadline.remaining())))
                continue
            break
    finally:
        conn.close()
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    if snap.version > latest:
        raise _newer(snap.version, latest)
    _require_tables(snap)


def _enter_wal(conn: sqlite3.Connection, deadline: _Deadline) -> None:
    """Switch to WAL, retrying while another opener holds the lock (PRAGMA ignores busy_timeout)."""
    _budget(conn, deadline)
    current = conn.execute("PRAGMA journal_mode").fetchone()
    if current is not None and str(current[0]).lower() == "wal":
        return
    while True:
        _budget(conn, deadline)
        try:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            break
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
            left = deadline.remaining()
            if left <= 0:
                raise
            time.sleep(min(_POLL_SECONDS, left))
    if mode is None or str(mode[0]).lower() != "wal":
        raise _internal("state.db cannot use WAL mode")


def _configure(conn: sqlite3.Connection, deadline: _Deadline) -> None:
    _budget(conn, deadline)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA trusted_schema = OFF")


def open_store(
    env: Mapping[str, str] | None = None,
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> Store:
    """Create the state directory, open ``state.db`` and migrate it."""
    deadline = _Deadline(BUSY_TIMEOUT_MS)
    conn: sqlite3.Connection | None = None
    try:
        paths = _ensure(env, tighten=False)
        ident = _inspect_db(paths.db)
        _refuse_unsafe_sidecars(paths.db)
        _precheck(paths.db, ident, len(migrations), deadline)
        # The version is acceptable: now tighten what the caller owns.
        _ensure(env, tighten=True)
        fd = open_state_file(paths.db)
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        if (st.st_dev, st.st_ino) != ident:
            raise _internal(f"{DB_NAME} changed while it was being opened")
        _refuse_unsafe_sidecars(paths.db)
        conn = _connect(paths.db, ident, "rw", deadline)
        _configure(conn, deadline)
        _enter_wal(conn, deadline)
        version = migrate(conn, migrations, deadline=deadline)
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    except StateError:
        if conn is not None:
            conn.close()
        raise
    except sqlite3.OperationalError as exc:
        if conn is not None:
            conn.close()
        if _is_busy(exc):
            raise _busy() from None
        raise _internal("state.db cannot be used") from None
    except sqlite3.DatabaseError:
        if conn is not None:
            conn.close()
        raise _internal("state.db is corrupt or not a database") from None
    except BaseException:
        if conn is not None:
            conn.close()
        raise
    return Store(conn, paths, version)
