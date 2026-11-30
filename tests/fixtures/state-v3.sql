-- A frozen copy of schema version 3 (version 2, the draft store's triggers, plus the lease table) with rows. Never edit: it stands for a database an older tool wrote.
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta (key, value) VALUES ('schema_version', '1');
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
) STRICT;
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
) STRICT;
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
END;
CREATE TRIGGER attempts_are_append_only_insert
BEFORE INSERT ON attempts
WHEN NEW.outcome != 'unknown'
    OR NEW.ticket_key IS NOT NULL
    OR NEW.ended_at IS NOT NULL
    OR EXISTS (SELECT 1 FROM attempts WHERE draft_id = NEW.draft_id AND n = NEW.n)
BEGIN
    SELECT RAISE(ABORT, 'attempts are append-only');
END;
CREATE TRIGGER drafts_insert_never_replaces
BEFORE INSERT ON drafts
WHEN EXISTS (SELECT 1 FROM drafts WHERE draft_id = NEW.draft_id)
BEGIN
    SELECT RAISE(ABORT, 'a draft is never replaced');
END;
CREATE TRIGGER attempts_are_append_only_delete
BEFORE DELETE ON attempts
WHEN EXISTS (SELECT 1 FROM drafts WHERE draft_id = OLD.draft_id)
BEGIN
    SELECT RAISE(ABORT, 'attempts are append-only');
END;
CREATE TRIGGER drafts_seed_is_written_once
BEFORE UPDATE OF seed ON drafts
WHEN NEW.seed IS NOT OLD.seed
BEGIN
    SELECT RAISE(ABORT, 'the seed is written once');
END;
CREATE TRIGGER drafts_id_is_fixed
BEFORE UPDATE OF draft_id ON drafts
WHEN NEW.draft_id IS NOT OLD.draft_id
BEGIN
    SELECT RAISE(ABORT, 'the draft id never changes');
END;
INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, title)
VALUES ('old-1', 'ready', 'headless', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 's', 'p', 'First');
INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, title)
VALUES ('old-2', 'unknown', 'interactive', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z', 's', 'p', 'Second');
INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, started_at)
VALUES ('old-2', 1, 0, 's', 'p', 'att-1', 'ticket-create:old-2', '2026-01-02T00:01:00Z');
CREATE TABLE lease (
    draft_id TEXT PRIMARY KEY CHECK (length(draft_id) > 0),
    pid INTEGER NOT NULL CHECK (pid > 0),
    start_time TEXT NOT NULL,
    token TEXT NOT NULL CHECK (length(token) = 32 AND token NOT GLOB '*[^0-9a-f]*'),
    expires_at REAL NOT NULL
) STRICT;
INSERT INTO lease (draft_id, pid, start_time, token, expires_at)
VALUES ('old-1', 4242, 'boot:1', '0123456789abcdef0123456789abcdef', 1700000000.0);
UPDATE meta SET value = '3' WHERE key = 'schema_version';
