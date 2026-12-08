ALTER TABLE applications ADD COLUMN form_url TEXT;
ALTER TABLE applications ADD COLUMN hurdle_link TEXT;
ALTER TABLE applications ADD COLUMN hurdle_action TEXT;
ALTER TABLE applications ADD COLUMN hurdle_at TEXT;
CREATE TABLE form_runs (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    job_id          INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    trigger         TEXT    NOT NULL,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    outcome         TEXT,
    hurdle_type     TEXT,
    url             TEXT,
    final_url       TEXT,
    pages           INTEGER NOT NULL DEFAULT 0,
    fields          TEXT    NOT NULL DEFAULT '[]',
    notes           TEXT    NOT NULL DEFAULT '[]',
    screenshots     TEXT    NOT NULL DEFAULT '[]',
    error           TEXT
);
CREATE INDEX idx_form_runs_app ON form_runs (application_id, id);
CREATE TABLE questions (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    job_id          INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    text            TEXT    NOT NULL,
    norm            TEXT    NOT NULL,
    kind            TEXT    NOT NULL,
    options         TEXT    NOT NULL DEFAULT '[]',
    required        INTEGER NOT NULL DEFAULT 1,
    status          TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'dismissed')),
    answer_id       INTEGER REFERENCES answers (id) ON DELETE SET NULL,
    created_at      TEXT    NOT NULL,
    answered_at     TEXT,
    UNIQUE (application_id, norm)
);
CREATE INDEX idx_questions_status ON questions (status, created_at);
