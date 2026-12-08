ALTER TABLE applications ADD COLUMN auto INTEGER NOT NULL DEFAULT 0;
ALTER TABLE applications ADD COLUMN attempted_at TEXT;
ALTER TABLE applications ADD COLUMN ready_reason TEXT;
ALTER TABLE form_runs ADD COLUMN submitted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE form_runs ADD COLUMN confirm_url TEXT;
ALTER TABLE form_runs ADD COLUMN confirm_text TEXT;
ALTER TABLE form_runs ADD COLUMN confirm_screenshot TEXT;
CREATE TABLE e2e_checks (
    name        TEXT PRIMARY KEY,
    passed      INTEGER NOT NULL,
    detail      TEXT,
    ran_at      TEXT NOT NULL
);
CREATE TABLE settings (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT NOT NULL
);
