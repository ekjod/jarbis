CREATE TABLE captures (
    id         INTEGER PRIMARY KEY,
    kind       TEXT    NOT NULL,
    url        TEXT,
    title      TEXT,
    raw_text   TEXT,
    extracted  TEXT    NOT NULL,
    note       TEXT,
    status     TEXT    NOT NULL CHECK (status IN ('pending', 'saved', 'discarded')),
    job_id     INTEGER REFERENCES jobs (id) ON DELETE SET NULL,
    created_at TEXT    NOT NULL
);
CREATE INDEX idx_captures_status ON captures (status, created_at);
