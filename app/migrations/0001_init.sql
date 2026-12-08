CREATE TABLE profile_items (
    id              INTEGER PRIMARY KEY,
    section         TEXT    NOT NULL,
    subsection      TEXT    NOT NULL DEFAULT '',
    item_key        TEXT,
    value           TEXT    NOT NULL,
    depth           INTEGER NOT NULL DEFAULT 0,
    position        INTEGER NOT NULL DEFAULT 0,
    verified        INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    source          TEXT    NOT NULL,
    source_line     INTEGER,
    source_line_end INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_profile_items_section ON profile_items (section, position);
CREATE TABLE facts (
    id              INTEGER PRIMARY KEY,
    category        TEXT    NOT NULL CHECK (category IN ('experience', 'project')),
    entity          TEXT    NOT NULL,
    role            TEXT,
    text            TEXT    NOT NULL,
    note            TEXT,
    numbers         TEXT    NOT NULL DEFAULT '[]',
    on_cv           INTEGER NOT NULL DEFAULT 1 CHECK (on_cv IN (0, 1)),
    is_simulation   INTEGER NOT NULL DEFAULT 0 CHECK (is_simulation IN (0, 1)),
    position        INTEGER NOT NULL DEFAULT 0,
    verified        INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    source          TEXT    NOT NULL,
    source_text     TEXT,
    source_line     INTEGER,
    source_line_end INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_facts_entity ON facts (category, position);
CREATE TABLE answers (
    id              INTEGER PRIMARY KEY,
    kind            TEXT    NOT NULL CHECK (kind IN ('standard', 'bank')),
    question        TEXT    NOT NULL,
    answer          TEXT    NOT NULL,
    rule            TEXT,
    tags            TEXT    NOT NULL DEFAULT '[]',
    position        INTEGER NOT NULL DEFAULT 0,
    verified        INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    source          TEXT    NOT NULL,
    source_line     INTEGER,
    source_line_end INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_answers_kind ON answers (kind, position);
CREATE TABLE cv_versions (
    id              INTEGER PRIMARY KEY,
    label           TEXT    NOT NULL UNIQUE,
    display_name    TEXT    NOT NULL,
    file_name       TEXT,
    role_families   TEXT    NOT NULL DEFAULT '[]',
    notes           TEXT,
    original_name   TEXT,
    file_path       TEXT,
    sha256          TEXT,
    page_count      INTEGER,
    text_content    TEXT,
    uploaded_at     TEXT,
    source          TEXT    NOT NULL,
    source_line     INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE TABLE audit_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT    NOT NULL,
    actor       TEXT    NOT NULL CHECK (actor IN ('me', 'scheduler', 'system')),
    action      TEXT    NOT NULL,
    entity_type TEXT,
    entity_id   INTEGER,
    details     TEXT
);
CREATE INDEX idx_audit_ts ON audit_log (ts);
CREATE INDEX idx_audit_action ON audit_log (action);
