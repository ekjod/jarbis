from __future__ import annotations
import functools
import http.server
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Dict, List
from ..config import Config
from ..db import connect, migrate, utcnow
SAMPLES = Path(__file__).resolve().parent / 'samples'
DEMO = [('google_form.html', 'Sample Co (demo)', 'Category Manager (B2C)', 'google_form'), ('greenhouse.html', 'Kestrel (demo)', 'Key Account Manager', 'greenhouse')]

class _Quiet(http.server.SimpleHTTPRequestHandler):

    def log_message(self, *a, **k):
        pass

def run_demo(cfg: Config, *, keep_open: bool=True, session=None, wait_closed=None) -> List[Dict]:
    from .runner import run_form
    tmp = Path(tempfile.mkdtemp(prefix='job-assistant-demo-'))
    db = tmp / 'app.db'
    src = sqlite3.connect(str(cfg.db_path))
    dst = sqlite3.connect(str(db))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    demo_cfg = cfg.model_copy(deep=True)
    demo_cfg.paths.database = str(db)
    demo_cfg._root = cfg.root
    if not Path(demo_cfg.paths.cvs_dir).is_absolute():
        demo_cfg.paths.cvs_dir = str(cfg.cvs_dir)
    handler = functools.partial(_Quiet, directory=str(SAMPLES))
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_address[1]}'
    out = []
    conn = connect(db)
    try:
        migrate(conn)
        for page, company, role, method in DEMO:
            now = utcnow()
            with conn:
                jid = conn.execute("INSERT INTO jobs (dedupe_key, role_title, company, platform, apply_method, apply_url, source_url, status, created_at, updated_at, role_family, cv_label) VALUES (?,?,?,?,?,?,?,'new',?,?,'sales_bd','general')", (f'demo|{page}', role, company, method, method, f'{base}/{page}', f'{base}/{page}', now, now)).lastrowid
            kw = {'keep_open': keep_open}
            if session:
                kw['session'] = session
            if wait_closed:
                kw['wait_closed'] = wait_closed
            r = run_form(conn, demo_cfg, jid, actor='me', trigger='me', **kw)
            r['company'], r['role'] = (company, role)
            out.append(r)
    finally:
        conn.close()
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    return out
