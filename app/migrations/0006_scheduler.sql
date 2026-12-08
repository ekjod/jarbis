CREATE TABLE scheduler_runs (
    id          INTEGER PRIMARY KEY,
    job         TEXT    NOT NULL,
    trigger     TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    status      TEXT    NOT NULL CHECK (status IN ('running', 'ok', 'error', 'skipped')),
    summary     TEXT
);
CREATE INDEX idx_scheduler_runs_job ON scheduler_runs (job, started_at);
ALTER TABLE applications ADD COLUMN sent_at TEXT;
ALTER TABLE applications ADD COLUMN note TEXT;
