CREATE TABLE applications (
    id              INTEGER PRIMARY KEY,
    job_id          INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    company_role    TEXT    NOT NULL UNIQUE,
    method          TEXT    NOT NULL,
    state           TEXT    NOT NULL CHECK (state IN ('draft', 'ready', 'submitted', 'blocked', 'failed', 'uncertain')),
    hurdle_type     TEXT,
    hurdle_reason   TEXT,
    to_address      TEXT,
    real_to_address TEXT,
    address_evidence TEXT,
    subject         TEXT,
    body            TEXT,
    cv_label        TEXT,
    cv_file         TEXT,
    warnings        TEXT,
    gmail_account   TEXT,
    gmail_message_id TEXT,
    test_mode       INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_applications_created ON applications (created_at);
