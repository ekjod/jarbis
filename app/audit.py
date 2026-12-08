from __future__ import annotations
import json
import sqlite3
from typing import Any, Optional
from .db import utcnow
ACTORS = ('me', 'scheduler', 'system')

def log(conn: sqlite3.Connection, actor: str, action: str, entity_type: Optional[str]=None, entity_id: Optional[int]=None, details: Any=None) -> int:
    if actor not in ACTORS:
        raise ValueError(f'actor must be one of {ACTORS}, got {actor!r}')
    cur = conn.execute('INSERT INTO audit_log (ts, actor, action, entity_type, entity_id, details) VALUES (?, ?, ?, ?, ?, ?)', (utcnow(), actor, action, entity_type, entity_id, json.dumps(details, ensure_ascii=False, default=str) if details is not None else None))
    return int(cur.lastrowid)

def recent(conn: sqlite3.Connection, limit: int=200, action: Optional[str]=None):
    if action:
        return conn.execute('SELECT * FROM audit_log WHERE action LIKE ? ORDER BY id DESC LIMIT ?', (f'{action}%', limit)).fetchall()
    return conn.execute('SELECT * FROM audit_log ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
