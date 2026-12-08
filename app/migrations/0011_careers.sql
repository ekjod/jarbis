CREATE TABLE companies (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL UNIQUE,
    aliases         TEXT    NOT NULL DEFAULT '[]',
    sector          TEXT,
    sub_sector      TEXT,
    company_type    TEXT,
    cities          TEXT,
    roles_offered   TEXT,
    source          TEXT    NOT NULL,
    ats             TEXT    NOT NULL DEFAULT 'unknown',
    board           TEXT,
    careers_url     TEXT,
    detected_by     TEXT,
    status          TEXT    NOT NULL DEFAULT 'unchecked',
    enabled         INTEGER NOT NULL DEFAULT 1,
    detect_tried_at TEXT,
    last_checked_at TEXT,
    last_ok_at      TEXT,
    last_error      TEXT,
    jobs_seen       INTEGER NOT NULL DEFAULT 0,
    jobs_kept       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_companies_ats ON companies (ats, enabled);
CREATE TABLE feed_runs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL,
    trigger     TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    status      TEXT    NOT NULL DEFAULT 'running',
    summary     TEXT
);
CREATE INDEX idx_feed_runs ON feed_runs (kind, id);
ALTER TABLE jobs ADD COLUMN company_id INTEGER REFERENCES companies (id) ON DELETE SET NULL;
ALTER TABLE jobs ADD COLUMN taken_down_at TEXT;
CREATE INDEX idx_jobs_company ON jobs (company_id);
