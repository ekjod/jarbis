CREATE TABLE alert_emails (
    id           INTEGER PRIMARY KEY,
    gmail_msgid  TEXT    NOT NULL UNIQUE,
    message_id   TEXT,
    site         TEXT    NOT NULL,
    sender       TEXT    NOT NULL,
    subject      TEXT,
    received_at  TEXT    NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('parsed', 'no_jobs', 'unknown_format', 'error')),
    jobs_found   INTEGER NOT NULL DEFAULT 0,
    note         TEXT,
    labelled     INTEGER NOT NULL DEFAULT 0 CHECK (labelled IN (0, 1)),
    processed_at TEXT    NOT NULL
);
CREATE INDEX idx_alert_emails_received ON alert_emails (received_at);
CREATE TABLE jobs (
    id              INTEGER PRIMARY KEY,
    dedupe_key      TEXT    NOT NULL UNIQUE,
    platform        TEXT    NOT NULL,
    platform_job_id TEXT,
    company         TEXT,
    role_title      TEXT    NOT NULL,
    location        TEXT,
    work_mode       TEXT,
    experience_text TEXT,
    experience_min  INTEGER,
    experience_max  INTEGER,
    salary_text     TEXT,
    source_url      TEXT    NOT NULL,
    apply_method    TEXT    NOT NULL DEFAULT 'unknown',
    apply_url       TEXT,
    apply_email     TEXT,
    jd_text         TEXT,
    jd_status       TEXT    NOT NULL DEFAULT 'not_available',
    posted_after    TEXT,
    posted_before   TEXT,
    status          TEXT    NOT NULL DEFAULT 'new',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_jobs_created ON jobs (created_at);
CREATE TABLE job_sources (
    id              INTEGER PRIMARY KEY,
    job_id          INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    source          TEXT    NOT NULL,
    source_url      TEXT    NOT NULL,
    alert_email_id  INTEGER REFERENCES alert_emails (id) ON DELETE SET NULL,
    evidence        TEXT,
    seen_at         TEXT    NOT NULL,
    UNIQUE (job_id, source_url, alert_email_id)
);
