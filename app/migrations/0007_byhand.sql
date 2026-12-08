ALTER TABLE jobs ADD COLUMN last_seen_at TEXT;
UPDATE jobs SET last_seen_at = COALESCE(
    (SELECT MAX(e.received_at) FROM job_sources s JOIN alert_emails e ON e.id = s.alert_email_id
      WHERE s.job_id = jobs.id),
    posted_before, created_at);
CREATE TABLE manual_picks (
    id         INTEGER PRIMARY KEY,
    job_id     INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    pick_date  TEXT    NOT NULL,
    position   INTEGER NOT NULL,
    state      TEXT    NOT NULL DEFAULT 'todo' CHECK (state IN ('todo', 'applied', 'closed', 'dismissed')),
    acted_at   TEXT,
    created_at TEXT    NOT NULL,
    UNIQUE (job_id, pick_date)
);
CREATE INDEX idx_manual_picks_date ON manual_picks (pick_date, position);
ALTER TABLE scheduler_runs ADD COLUMN retryable INTEGER NOT NULL DEFAULT 0;
