-- A frozen copy of schema version 1 with rows. Never edit: it stands for a database an older tool wrote.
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
INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, title)
VALUES ('old-1', 'ready', 'headless', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 's', 'p', 'First');
INSERT INTO drafts (draft_id, status, origin, created_at, updated_at, site, project, title)
VALUES ('old-2', 'unknown', 'interactive', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z', 's', 'p', 'Second');
INSERT INTO attempts (draft_id, n, generation, site, project, attempt_id, key, started_at)
VALUES ('old-2', 1, 0, 's', 'p', 'att-1', 'ticket-create:old-2', '2026-01-02T00:01:00Z');
