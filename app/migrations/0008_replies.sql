CREATE TABLE replies (
    id             INTEGER PRIMARY KEY,
    gmail_msgid    TEXT    NOT NULL UNIQUE,
    account        TEXT    NOT NULL,
    application_id INTEGER REFERENCES applications (id) ON DELETE SET NULL,
    job_id         INTEGER REFERENCES jobs (id) ON DELETE SET NULL,
    from_addr      TEXT,
    from_name      TEXT,
    subject        TEXT,
    snippet        TEXT,
    received_at    TEXT    NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('rejection', 'interview', 'assessment', 'info_request',
                                                    'confirmation', 'other')),
    matched_by     TEXT,
    seen           INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT    NOT NULL
);
CREATE INDEX idx_replies_application ON replies (application_id);
CREATE INDEX idx_replies_received ON replies (received_at);
ALTER TABLE applications ADD COLUMN last_reply_kind TEXT;
ALTER TABLE applications ADD COLUMN last_reply_at TEXT;
ALTER TABLE applications ADD COLUMN followup_state TEXT;
ALTER TABLE applications ADD COLUMN followup_at TEXT;
ALTER TABLE applications ADD COLUMN followup_message_id TEXT;
CREATE TABLE summaries (
    id         INTEGER PRIMARY KEY,
    day        TEXT    NOT NULL,
    trigger    TEXT    NOT NULL,
    to_addr    TEXT,
    subject    TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    status     TEXT    NOT NULL CHECK (status IN ('sent', 'error', 'preview')),
    error      TEXT,
    created_at TEXT    NOT NULL
);
CREATE INDEX idx_summaries_day ON summaries (day);
