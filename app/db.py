from __future__ import annotations
import datetime as dt
import sqlite3
from pathlib import Path
from typing import List
MIGRATIONS_DIR = Path(__file__).resolve().parent / 'migrations'

def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')

def connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA journal_mode = WAL')
    conn.execute('PRAGMA busy_timeout = 5000')
    return conn

def applied_migrations(conn: sqlite3.Connection) -> List[str]:
    conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)')
    return [r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')]

def migrate(conn: sqlite3.Connection, migrations_dir: Path=MIGRATIONS_DIR) -> List[str]:
    done = set(applied_migrations(conn))
    conn.commit()
    newly: List[str] = []
    for f in sorted(Path(migrations_dir).glob('*.sql')):
        version = f.stem
        if version in done:
            continue
        sql = f.read_text(encoding='utf-8')
        script = f"BEGIN;\n{sql}\nINSERT INTO schema_migrations (version, applied_at) VALUES ('{version}', '{utcnow()}');\nCOMMIT;"
        try:
            conn.executescript(script)
        except Exception:
            conn.rollback()
            raise
        newly.append(version)
    return newly
JOB_TAB = "CASE WHEN status = 'applied' OR EXISTS (SELECT 1 FROM applications ja WHERE ja.job_id = jobs.id AND ja.state = 'submitted') THEN 'applied' WHEN status = 'dismissed' THEN 'removed' WHEN status IN ('expired', 'closed') THEN 'skip' WHEN status = 'drafted' OR EXISTS (SELECT 1 FROM applications ja WHERE ja.job_id = jobs.id AND ja.state IN ('draft', 'ready', 'blocked', 'uncertain')) THEN 'in_progress' WHEN fit_decision = 'skip' THEN 'skip' WHEN fit_decision IS NULL THEN 'unscored' ELSE fit_decision END"

def table_counts(conn: sqlite3.Connection) -> dict:
    out = {}
    for t in ('profile_items', 'facts', 'answers', 'cv_versions', 'audit_log'):
        out[t] = conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
    out['verified_profile_items'] = conn.execute('SELECT COUNT(*) FROM profile_items WHERE verified = 1').fetchone()[0]
    out['cvs_uploaded'] = conn.execute('SELECT COUNT(*) FROM cv_versions WHERE file_path IS NOT NULL').fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for t in ('jobs', 'alert_emails'):
        out[t] = conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] if t in tables else 0
    out.update({'jobs_apply': 0, 'jobs_review': 0, 'jobs_skip': 0, 'jobs_unscored': 0, 'jobs_applied': 0})
    if 'jobs' in tables:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(jobs)')}
        if 'fit_decision' in cols:
            for tab, n in conn.execute(f'SELECT {JOB_TAB}, COUNT(*) FROM jobs GROUP BY 1'):
                out[f'jobs_{tab}'] = n
    return out
