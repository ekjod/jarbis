CREATE TABLE llm_calls (
    id                  INTEGER PRIMARY KEY,
    ts                  TEXT NOT NULL,
    purpose             TEXT NOT NULL,
    model               TEXT NOT NULL,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_usd            REAL,
    ok                  INTEGER NOT NULL DEFAULT 1,
    error               TEXT
);
CREATE INDEX llm_calls_ts ON llm_calls (ts);
ALTER TABLE questions ADD COLUMN draft TEXT;
ALTER TABLE questions ADD COLUMN draft_note TEXT;
