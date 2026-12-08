from __future__ import annotations
import functools
import http.server
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional
from . import engine as E
from .config import Config
from .db import connect, migrate, utcnow
SAMPLES = Path(__file__).resolve().parent / 'forms' / 'samples'

class _Quiet(http.server.SimpleHTTPRequestHandler):

    def log_message(self, *a, **k):
        pass

class _Env:

    def __init__(self, cfg: Config):
        self.tmp = Path(tempfile.mkdtemp(prefix='job-assistant-e2e-'))
        db = self.tmp / 'app.db'
        src, dst = (sqlite3.connect(str(cfg.db_path)), sqlite3.connect(str(db)))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        self.cfg = cfg.model_copy(deep=True)
        self.cfg.paths.database = str(db)
        self.cfg._root = cfg.root
        if not Path(self.cfg.paths.cvs_dir).is_absolute():
            self.cfg.paths.cvs_dir = str(cfg.cvs_dir)
        self.conn = connect(db)
        migrate(self.conn)
        handler = functools.partial(_Quiet, directory=str(SAMPLES))
        self.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.srv.server_address[1]}'

    def job(self, url: Optional[str], company: str, role: str='End-to-end check', method: str='company_site', email: Optional[str]=None) -> int:
        now = utcnow()
        with self.conn:
            return self.conn.execute("INSERT INTO jobs (dedupe_key, role_title, company, platform, apply_method, apply_url, apply_email, source_url, status, fit_score, fit_decision, posted_before, created_at, updated_at, role_family, cv_label) VALUES (?,?,?,?,?,?,?,?,'new',90,'apply',?,?,?,'sales_bd','general')", (f'e2e|{company}|{role}'.lower(), role, company, 'company', method, url, email, url or 'https://example.com/e2e', now, now, now)).lastrowid

    def close(self):
        self.conn.close()
        self.srv.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

def _gate(env: _Env):

    def gate(info):
        job = dict(env.conn.execute('SELECT * FROM jobs WHERE id = ?', (info['job']['id'],)).fetchone())
        app = dict(env.conn.execute('SELECT * FROM applications WHERE id = ?', (info['app']['id'],)).fetchone())
        v = E.check(env.conn, env.cfg, job, app, form_run=info, ignore_mode=True)
        return '; '.join(v.reasons) if not v.ok else None
    return gate

def check_test_recipient(env: _Env, real: Config, log: Callable) -> (bool, str):
    if not real.test_mode.enabled:
        return (False, 'test mode is off: turn it on for this check')
    from .cvs import cv_file_path
    cv = env.conn.execute("SELECT * FROM cv_versions WHERE label = 'general' AND file_path IS NOT NULL").fetchone()
    if not cv or not cv_file_path(env.cfg, cv).is_file():
        return (False, 'no General CV uploaded')
    jid = env.job(None, 'E2E Sample Co', email='hiring@e2e-sample.example')
    now = utcnow()
    with env.conn:
        aid = env.conn.execute("INSERT INTO applications (job_id, company_role, method, state, to_address, real_to_address, address_evidence, subject, body, cv_label, cv_file, warnings, test_mode, created_at, updated_at) VALUES (?, (SELECT dedupe_key FROM jobs WHERE id = ?), 'email', 'draft', ?, 'hiring@e2e-sample.example', 'Send CVs to hiring@e2e-sample.example', '[E2E TEST] Job Assistant check – please ignore', ?, 'general', ?, '[]', 1, ?, ?)", (jid, jid, real.test_mode.email_recipient, "This is the Job Assistant's end-to-end check (SPEC §12.2). It was sent to your test address because test mode is on. Nothing was sent to any employer.", cv['file_path'], now, now)).lastrowid
    app = dict(env.conn.execute('SELECT * FROM applications WHERE id = ?', (aid,)).fetchone())
    log('  sending one test email to ' + real.test_mode.email_recipient)
    res = E.send_email_application(env.conn, env.cfg, app, actor='me')
    a = dict(env.conn.execute('SELECT * FROM applications WHERE id = ?', (aid,)).fetchone())
    if res != 'submitted':
        return (False, f"the send ended '{res}': {a.get('note')}")
    if a['to_address'] != real.test_mode.email_recipient:
        return (False, f'it went to {a['to_address']}, not the test address')
    found = _arrived(real, a['gmail_message_id'], log)
    if found is None:
        return (True, f'sent to {a['to_address']} (message {a['gmail_message_id']}); arrival not checked (no alerts-account password)')
    return (True, f'sent to and received at {a['to_address']}') if found else (False, "sent, but it didn't arrive at the test address within 2 minutes")

def _arrived(cfg: Config, message_id: str, log: Callable) -> Optional[bool]:
    from .mail.imap_client import GmailIMAP, has_credentials
    acct = next((a for a in cfg.gmail.accounts if a.address.lower() == cfg.test_mode.email_recipient.lower()), None)
    if acct is None or not has_credentials(cfg.account_credentials(acct)):
        return None
    for _ in range(12):
        try:
            with GmailIMAP(cfg, acct) as client:
                if client.search('rfc822msgid:' + message_id.strip('<>')):
                    return True
        except Exception as exc:
            log(f'  (checking the test inbox: {exc})')
        time.sleep(10)
    return False

def check_sample_form(env: _Env, real: Config, log: Callable, session=None) -> (bool, str):
    from .forms.runner import run_form
    url = real.test_mode.sample_form_url
    if not url:
        return (False, 'no sample form yet: create one and put its link in config.yaml → test_mode.sample_form_url')
    jid = env.job(url, 'E2E Sample Form', method='google_form')
    log('  filling and submitting your sample Google Form')
    kw = {'session': session} if session else {}
    r = run_form(env.conn, env.cfg, jid, actor='me', trigger='engine', submit_gate=_gate(env), **kw)
    kept = _keep_shots(real, r)
    where = f' · screenshots in {kept}' if kept else ''
    if r['status'] != 'submitted':
        why = r.get('held') or r.get('action') or r.get('error') or r['status']
        filled = [f'{f['label']}={f.get('value') or f['status']}' for f in r.get('fields', [])]
        return (False, f'not submitted: {why}' + (f' · fields: {'; '.join(filled)[:600]}' if filled else '') + where)
    up = [f for f in r['fields'] if f['kind'] in ('gfile', 'file')]
    if up and (not all((f['status'] == 'filled' for f in up))):
        return (False, "submitted, but the CV wasn't uploaded")
    return (True, f'submitted; confirmation saved ({(r['confirmation'] or {}).get('text', '')[:80]!r}){where}')

def _keep_shots(real: Config, r: Dict) -> Optional[str]:
    from .forms.runner import forms_dir
    shots = list(r.get('screenshots') or []) + [(r.get('confirmation') or {}).get('shot')]
    shots = [s for s in shots if s and Path(s).exists()]
    if not shots:
        return None
    dest = forms_dir(real) / 'e2e'
    dest.mkdir(parents=True, exist_ok=True)
    for s in shots:
        shutil.copy(s, dest / Path(s).name)
    return str(dest)

def check_blocked_paths(env: _Env, log: Callable, session=None) -> (bool, str):
    from .forms.questions import answer_group, open_groups
    from .forms.runner import run_form
    kw = {'session': session} if session else {}
    problems = []
    r = run_form(env.conn, env.cfg, env.job(f'{env.base}/login.html', 'E2E Login Co'), submit_gate=_gate(env), **kw)
    if r.get('hurdle') != 'login':
        problems.append(f'login wall gave {r['status']}/{r.get('hurdle')}')
    r = run_form(env.conn, env.cfg, env.job('http://127.0.0.1:9/down', 'E2E Down Co'), submit_gate=_gate(env), **kw)
    if r['status'] != 'error':
        problems.append(f'site error gave {r['status']}')
    jid = env.job(f'{env.base}/google_form.html', 'E2E Question Co', method='google_form')
    r = run_form(env.conn, env.cfg, jid, **kw)
    if r.get('hurdle') != 'unknown_question':
        problems.append(f'unknown question gave {r['status']}/{r.get('hurdle')}')
    else:
        g = [g for g in open_groups(env.conn) if g['applications'] == [r['application_id']]]
        answer_group(env.conn, [q['id'] for q in g[0]['questions']], 'End-to-end check answer.')
        r2 = run_form(env.conn, env.cfg, jid, trigger='resume', **kw)
        if r2['status'] != 'filled':
            problems.append(f'after answering, the re-run gave {r2['status']}')
    return (not problems, '; '.join(problems) or 'login → blocked: login · site error → blocked: error · unknown question → blocked, then filled again after the answer')

def check_uncertain(env: _Env, log: Callable, session=None) -> (bool, str):
    from .forms.runner import run_form
    kw = {'session': session} if session else {}
    jid = env.job(f'{env.base}/submit_silent.html', 'E2E Quiet Co')
    r = run_form(env.conn, env.cfg, jid, trigger='engine', submit_gate=_gate(env), **kw)
    if r['status'] != 'uncertain':
        return (False, f"a submit with no confirmation gave '{r['status']}' ({r.get('held') or r.get('error')})")
    r2 = run_form(env.conn, env.cfg, jid, trigger='engine', submit_gate=_gate(env), **kw)
    if r2['status'] != 'uncertain' or r2.get('run_id'):
        return (False, 'the uncertain application was tried again')
    return (True, 'marked uncertain; the second attempt was refused without opening the form')

def check_duplicate(env: _Env, log: Callable, session=None) -> (bool, str):
    from .forms.runner import run_form
    kw = {'session': session} if session else {}
    jid = env.job(f'{env.base}/submit_ok.html', 'E2E Once Co')
    r = run_form(env.conn, env.cfg, jid, trigger='engine', submit_gate=_gate(env), **kw)
    if r['status'] != 'submitted':
        return (False, f"the first application gave '{r['status']}' ({r.get('held') or r.get('error')})")
    r2 = run_form(env.conn, env.cfg, jid, trigger='engine', submit_gate=_gate(env), **kw)
    if r2['status'] != 'already_applied':
        return (False, f"the second attempt gave '{r2['status']}'")
    return (True, 'first submitted with confirmation; the second was refused (already applied)')

def run_checks(cfg: Config, names: Optional[List[str]]=None, *, log: Callable=print, session=None) -> Dict[str, Dict]:
    names = names or list(E.E2E_CHECKS)
    env = _Env(cfg)
    results: Dict[str, Dict] = {}
    try:
        for name in names:
            log(f'• {E.E2E_CHECKS[name]}')
            try:
                if name == 'test_recipient':
                    ok, detail = check_test_recipient(env, cfg, log)
                elif name == 'sample_form':
                    ok, detail = check_sample_form(env, cfg, log, session)
                elif name == 'blocked_paths':
                    ok, detail = check_blocked_paths(env, log, session)
                elif name == 'uncertain':
                    ok, detail = check_uncertain(env, log, session)
                else:
                    ok, detail = check_duplicate(env, log, session)
            except Exception as exc:
                ok, detail = (False, f'{type(exc).__name__}: {exc}')
            results[name] = {'passed': ok, 'detail': detail}
            log(f'  {('PASSED' if ok else 'NOT PASSED')}: {detail}')
    finally:
        env.close()
    real = connect(cfg.db_path)
    try:
        migrate(real)
        for name, r in results.items():
            E.record_check(real, name, r['passed'], r['detail'])
    finally:
        real.close()
    return results
