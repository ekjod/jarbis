from __future__ import annotations
import datetime as dt
import email.policy
import json
import smtplib
import sqlite3
import threading
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from . import audit
from .config import Config
from .db import connect, migrate, utcnow
FORM_METHODS = ('google_form', 'greenhouse', 'lever', 'workday', 'other_ats', 'ats', 'company_site')

def you_submit(cfg: Config, method: Optional[str]) -> bool:
    return cfg.career_sites_submit == 'you' and method in FORM_METHODS and (method != 'google_form')

def for_you_queue(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> List[int]:
    out: List[int] = []
    rows = conn.execute("SELECT a.id, a.job_id, a.method FROM applications a JOIN jobs j ON j.id = a.job_id WHERE (a.state IN ('ready', 'draft', 'uncertain') OR (a.state = 'blocked' AND a.hurdle_reason = 'filled for you to submit')) AND j.status != 'dismissed' AND j.fit_decision = 'apply' ORDER BY j.fit_score DESC, a.id").fetchall()
    for r in rows:
        if you_submit(cfg, r['method']) and r['job_id'] not in out:
            out.append(r['job_id'])
    for c in candidates(conn):
        if c.get('app_id'):
            continue
        job = _job(conn, c['job_id'])
        if not you_submit(cfg, job.get('apply_method')) or job['id'] in out:
            continue
        v = check(conn, cfg, job, None, now, for_you=True)
        if v.ok:
            out.append(job['id'])
    fit = {r[0]: r[1] or 0 for r in conn.execute(f'SELECT id, fit_score FROM jobs WHERE id IN ({','.join('?' * len(out))})', out)} if out else {}
    out = sorted(out, key=lambda j: -fit.get(j, 0))
    comp = {r[0]: (r[1] or '').lower() for r in conn.execute(f'SELECT id, company FROM jobs WHERE id IN ({','.join('?' * len(out))})', out)} if out else {}
    rounds: Dict[str, int] = {}
    keyed = []
    for i, j in enumerate(out):
        n = rounds.get(comp.get(j, ''), 0)
        rounds[comp.get(j, '')] = n + 1
        keyed.append((n, i, j))
    return [j for _n, _i, j in sorted(keyed)]
E2E_CHECKS = {'test_recipient': 'Test email goes to the test address (SPEC §12.2)', 'sample_form': 'Your sample Google Form is filled, the CV uploaded, submitted, and the confirmation saved (§12.3)', 'blocked_paths': 'Login wall, unknown question and site error are blocked; resume after answering works (§12.4)', 'uncertain': 'A submit with no confirmation is marked uncertain and never retried (§12.5)', 'duplicate': 'Applying twice to the same job: the second is refused (§12.6)'}
_engine_lock = threading.Lock()

@dataclass
class Verdict:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    waiting: Optional[str] = None

def get_setting(conn: sqlite3.Connection, key: str) -> Optional[str]:
    r = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    return r[0] if r else None

def set_setting(conn: sqlite3.Connection, key: str, value: Optional[str]) -> None:
    with conn:
        conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (key, value, utcnow()))

def e2e_status(conn: sqlite3.Connection) -> Dict[str, Dict]:
    rows = {r['name']: dict(r) for r in conn.execute('SELECT * FROM e2e_checks')}
    return {k: rows.get(k, {'name': k, 'passed': None, 'detail': None, 'ran_at': None}) | {'label': v} for k, v in E2E_CHECKS.items()}

def e2e_passed(conn: sqlite3.Connection) -> bool:
    return all((c['passed'] == 1 for c in e2e_status(conn).values()))

def record_check(conn: sqlite3.Connection, name: str, passed: bool, detail: str) -> None:
    with conn:
        conn.execute('INSERT INTO e2e_checks (name, passed, detail, ran_at) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET passed = excluded.passed, detail = excluded.detail, ran_at = excluded.ran_at', (name, 1 if passed else 0, detail[:2000], utcnow()))
        audit.log(conn, 'me', 'e2e.check', details={'name': name, 'passed': passed, 'detail': detail[:300]})

def method_group(method: str) -> str:
    return 'email' if method == 'email' else 'google_form' if method == 'google_form' else 'ats'

def _local_day_start(cfg: Config, now: dt.datetime) -> str:
    tz = ZoneInfo(cfg.timezone)
    return now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc).isoformat(timespec='seconds')

def sent_today(conn: sqlite3.Connection, cfg: Config, now: dt.datetime) -> Dict[str, int]:
    out = {'total': 0, 'email': 0, 'google_form': 0, 'ats': 0}
    for r in conn.execute("SELECT method, COUNT(*) FROM applications WHERE auto = 1 AND state IN ('submitted', 'uncertain') AND COALESCE(sent_at, attempted_at) >= ? GROUP BY method", (_local_day_start(cfg, now),)):
        out[method_group(r[0])] += r[1]
        out['total'] += r[1]
    return out

def company_this_week(conn: sqlite3.Connection, company: str, now: dt.datetime, app_id: Optional[int]=None) -> int:
    since = (now - dt.timedelta(days=7)).astimezone(dt.timezone.utc).isoformat(timespec='seconds')
    return conn.execute("SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id = a.job_id WHERE lower(trim(j.company)) = lower(trim(?)) AND a.state IN ('submitted', 'uncertain') AND a.id != ? AND COALESCE(a.sent_at, a.attempted_at, a.updated_at) >= ?", (company, app_id or -1, since)).fetchone()[0]

def daily_cap(conn: sqlite3.Connection, cfg: Config, now: dt.datetime) -> int:
    since = get_setting(conn, 'auto_since')
    if since and now - dt.datetime.fromisoformat(since) >= dt.timedelta(days=7):
        return cfg.daily_cap_after_first_week
    return cfg.daily_cap

def caps(conn: sqlite3.Connection, cfg: Config, now: dt.datetime) -> Dict[str, int]:
    pm = cfg.per_method_caps
    return {'total': daily_cap(conn, cfg, now), 'email': pm.email, 'google_form': pm.google_form, 'ats': pm.ats}

def in_window(cfg: Config, method: str, now: dt.datetime) -> bool:
    if method_group(method) != 'email':
        return cfg.send_window.forms_and_ats == 'always' or _in(cfg.send_window.forms_and_ats, cfg, now)
    return _in(cfg.send_window.email, cfg, now)

def _in(w, cfg: Config, now: dt.datetime) -> bool:
    local = now.astimezone(ZoneInfo(cfg.timezone))
    if local.strftime('%a').lower()[:3] not in [d.lower()[:3] for d in w.days]:
        return False
    a, b = w.hours.split('-')
    return dt.time.fromisoformat(a) <= local.time() <= dt.time.fromisoformat(b)

def is_test_url(cfg: Config, url: str) -> bool:
    host = (urlsplit(url or '').hostname or '').lower()
    if host in ('127.0.0.1', 'localhost', '::1'):
        return True
    sample = cfg.test_mode.sample_form_url
    return bool(sample) and (url or '').split('?')[0].rstrip('/').removesuffix('/viewform') == sample.split('?')[0].rstrip('/').removesuffix('/viewform')

def answers_unverified(conn: sqlite3.Connection, fields: List[Dict]) -> List[str]:
    bad = []
    for f in fields:
        if f.get('status') != 'filled':
            continue
        src = f.get('source') or ''
        if src.startswith('bank:'):
            r = conn.execute('SELECT verified FROM answers WHERE id = ?', (int(src.split(':')[1]),)).fetchone()
            if not r or r[0] != 1:
                bad.append(f['label'])
        elif not src:
            bad.append(f['label'])
    return bad

def check(conn: sqlite3.Connection, cfg: Config, job: Dict, app: Optional[Dict], now: Optional[dt.datetime]=None, *, form_run: Optional[Dict]=None, ignore_mode: bool=False, for_you: bool=False) -> Verdict:
    now = now or dt.datetime.now(dt.timezone.utc)
    reasons: List[str] = []
    if cfg.mode != 'auto' and (not ignore_mode):
        reasons.append('trial mode: drafts only')
    if not e2e_passed(conn) and (not ignore_mode):
        reasons.append("the end-to-end checks (SPEC §12) haven't all passed")
    if app and app.get('state') in ('submitted', 'uncertain'):
        reasons.append('already submitted' if app['state'] == 'submitted' else 'uncertain: never retried')
    if app and app.get('state') == 'blocked':
        reasons.append(f'blocked: {app.get('hurdle_type') or 'needs you'}')
    if app and app.get('state') == 'failed':
        reasons.append("failed earlier: press 'Try again' to allow it")
    if app and app.get('id') and conn.execute("SELECT 1 FROM form_runs WHERE application_id = ? AND trigger = 'paste' LIMIT 1", (app['id'],)).fetchone():
        reasons.append('a link you gave: you submit it yourself in its window')
    dup = conn.execute("SELECT id, state FROM applications WHERE company_role = ? AND id != ? AND state IN ('submitted', 'uncertain')", (job['dedupe_key'], app['id'] if app else -1)).fetchone()
    if dup or (job.get('status') == 'applied' and (not (app and app.get('state') == 'submitted'))):
        reasons.append('duplicate: this company + role was already applied to')
    if (job.get('fit_score') or 0) < cfg.fit_threshold or job.get('fit_decision') != 'apply':
        why = json.loads(job.get('fit_reasons') or '[]')
        reasons.append(f'fit {job.get('fit_score')} / {job.get('fit_decision')}' + (f' ({why[0]})' if why else ''))
    if job.get('status') == 'expired' or job.get('taken_down_at'):
        reasons.append('the job has expired')
    else:
        posted = job.get('posted_before') or job.get('created_at')
        if posted and now - dt.datetime.fromisoformat(posted) > dt.timedelta(days=cfg.max_job_age_days) and (not job.get('company_id')):
            reasons.append(f'posted more than {cfg.max_job_age_days} days ago')
    method = (app or {}).get('method') or ('email' if job.get('apply_email') else job.get('apply_method'))
    if method == 'email':
        if not app or app.get('state') not in ('draft', 'ready'):
            reasons.append('no email draft yet')
        else:
            if not app.get('real_to_address') or not app.get('address_evidence'):
                reasons.append("the address isn't shown in the job post")
            if not app.get('cv_file'):
                reasons.append('no CV attached')
            other = [w for w in json.loads(app.get('warnings') or '[]') if "isn't uploaded yet" not in w]
            if other:
                reasons.append('check first: ' + '; '.join(other)[:200])
            if not cfg.auto_send_email:
                reasons.append('email: you press Send in Gmail (automatic email sending is off)')
    elif method in FORM_METHODS:
        if you_submit(cfg, method) and (not for_you):
            reasons.append("career site: you press Submit (Career sites → Hurdles → 'Open career-site forms for me to submit')")
        if cfg.test_mode.enabled and (not is_test_url(cfg, (app or {}).get('form_url') or job.get('apply_url') or job.get('source_url') or '')):
            reasons.append('test mode: only your sample form is submitted')
        if form_run is not None:
            if form_run.get('notes'):
                reasons.append('needs you first: ' + '; '.join(form_run['notes'])[:240])
            bad = answers_unverified(conn, form_run.get('fields') or [])
            if bad and cfg.require_verified_answers:
                reasons.append('answers not verified: ' + ', '.join(bad[:4]))
    else:
        reasons.append(f'applied to by hand ({method})')
    if reasons:
        return Verdict(False, reasons)
    group = method_group(method)
    done, cap = (sent_today(conn, cfg, now), caps(conn, cfg, now))
    if done['total'] >= cap['total']:
        return Verdict(True, [], f'daily cap reached ({done['total']}/{cap['total']})')
    if done[group] >= cap[group]:
        return Verdict(True, [], f'{group} cap reached ({done[group]}/{cap[group]})')
    if cfg.max_per_company_per_week and job.get('company'):
        n = company_this_week(conn, job['company'], now, app['id'] if app else None)
        if n >= cfg.max_per_company_per_week:
            return Verdict(True, [], f'{job['company']}: {n} application(s) in the last 7 days (at most {cfg.max_per_company_per_week} a week to one company)')
    if not in_window(cfg, method, now):
        return Verdict(True, [], 'outside the send window (email: Mon–Sat 09:30–18:30)')
    return Verdict(True)

class SendFailed(Exception):
    pass

class SendUncertain(Exception):
    pass

def _message(cfg: Config, app: Dict, cv_path: Path) -> EmailMessage:
    import email.utils
    msg = EmailMessage(policy=email.policy.SMTP)
    msg['From'] = f'{cfg.person.name} <{cfg.addresses.send_from}>'
    real_to = app['real_to_address']
    msg['To'] = cfg.test_mode.email_recipient if cfg.test_mode.enabled else real_to
    msg['Subject'] = (f'[TEST → {real_to}] ' if cfg.test_mode.enabled else '') + app['subject']
    msg['Date'] = email.utils.formatdate(localtime=True)
    msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
    msg.set_content(app['body'])
    msg.add_attachment(cv_path.read_bytes(), maintype='application', subtype='pdf', filename=cfg.cv_file_name)
    return msg

def smtp_send(cfg: Config, msg: EmailMessage, smtp_factory=None) -> str:
    from .mail.imap_client import _ssl_context, read_credentials
    try:
        address, password = read_credentials(cfg.account_credentials(cfg.gmail.primary))
    except Exception as exc:
        raise SendFailed(f'no Gmail app password for the main account: {exc}') from exc
    factory = smtp_factory or (lambda host: smtplib.SMTP_SSL(host, 465, context=_ssl_context(), timeout=60))
    to = msg['To']
    try:
        smtp = factory(cfg.gmail.smtp_host)
        smtp.login(address, password)
        code, _ = smtp.mail(address)
        if code != 250:
            raise SendFailed(f'Gmail refused the sender ({code})')
        code, _ = smtp.rcpt(to)
        if code not in (250, 251):
            raise SendFailed(f'Gmail refused the recipient {to} ({code})')
    except SendFailed:
        raise
    except (OSError, smtplib.SMTPException) as exc:
        raise SendFailed(f'{type(exc).__name__}: {exc}') from exc
    try:
        code, resp = smtp.data(msg.as_bytes())
    except (OSError, smtplib.SMTPException) as exc:
        raise SendUncertain(f'{type(exc).__name__}: {exc}') from exc
    finally:
        try:
            smtp.quit()
        except Exception:
            pass
    if code != 250:
        raise SendUncertain(f'Gmail answered {code} {resp!r}')
    return msg['Message-ID']

def send_email_application(conn: sqlite3.Connection, cfg: Config, app: Dict, *, actor: str='scheduler', smtp_factory=None, imap_factory=None) -> str:
    from .cvs import cv_file_path
    now = utcnow()
    cv = conn.execute('SELECT * FROM cv_versions WHERE file_path = ?', (app['cv_file'],)).fetchone()
    cv_path = cv_file_path(cfg, cv) if cv else None
    if cv_path is None or not cv_path.is_file():
        _set(conn, app['id'], 'failed', 'the CV file is missing', actor)
        return 'failed'
    msg = _message(cfg, app, cv_path)
    with conn:
        conn.execute('UPDATE applications SET attempted_at = ?, updated_at = ? WHERE id = ?', (now, now, app['id']))
        audit.log(conn, actor, 'application.send_attempt', 'application', app['id'], {'to': msg['To'], 'real_to': app['real_to_address'], 'message_id': msg['Message-ID']})
    try:
        mid = smtp_send(cfg, msg, smtp_factory)
    except SendFailed as exc:
        _set(conn, app['id'], 'failed', str(exc), actor)
        return 'failed'
    except SendUncertain as exc:
        with conn:
            conn.execute("UPDATE applications SET state = 'uncertain', auto = 1, gmail_message_id = ?, to_address = ?, note = ?, hurdle_action = ?, hurdle_at = ?, updated_at = ? WHERE id = ?", (msg['Message-ID'], msg['To'], f'sent but not confirmed: {exc}', "The email was handed to Gmail but no clear OK came back. Look in Gmail → Sent; then press 'I applied myself' or 'Skip'. It is never sent again automatically.", now, now, app['id']))
            audit.log(conn, actor, 'application.uncertain', 'application', app['id'], {'error': str(exc)})
        return 'uncertain'
    sent = utcnow()
    with conn:
        old = app.get('gmail_message_id')
        conn.execute("UPDATE applications SET state = 'submitted', auto = 1, sent_at = ?, gmail_message_id = ?, to_address = ?, test_mode = ?, note = ?, updated_at = ? WHERE id = ?", (sent, mid, msg['To'], int(cfg.test_mode.enabled), 'sent by the assistant' + (' (test address)' if cfg.test_mode.enabled else ''), sent, app['id']))
        conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (sent, app['job_id']))
        audit.log(conn, actor, 'application.sent', 'application', app['id'], {'to': msg['To'], 'real_to': app['real_to_address'], 'message_id': mid, 'body': app['body'], 'test_mode': cfg.test_mode.enabled})
    if old:
        try:
            from .mail.imap_client import GmailIMAP
            factory = imap_factory or (lambda c, a: GmailIMAP(c, a))
            with factory(cfg, cfg.gmail.primary) as client:
                client.delete_draft(client.drafts_mailbox(), old)
        except Exception:
            pass
    return 'submitted'

def _set(conn, app_id: int, state: str, note: str, actor: str) -> None:
    now = utcnow()
    with conn:
        conn.execute('UPDATE applications SET state = ?, note = ?, updated_at = ? WHERE id = ?', (state, note, now, app_id))
        audit.log(conn, actor, f'application.{state}', 'application', app_id, {'note': note})

def candidates(conn: sqlite3.Connection) -> List[Dict]:
    rows = []
    for r in conn.execute("SELECT a.*, a.id AS app_id, j.* , a.state AS app_state, j.id AS job_id FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state IN ('draft', 'ready') ORDER BY j.fit_score DESC, a.id"):
        rows.append(dict(r))
    for r in conn.execute(f"SELECT j.*, j.id AS job_id FROM jobs j WHERE j.status = 'new' AND j.fit_decision = 'apply' AND j.apply_email IS NULL AND j.apply_method IN ({','.join('?' * len(FORM_METHODS))}) AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.company_role = j.dedupe_key) ORDER BY j.fit_score DESC, j.id", FORM_METHODS):
        rows.append(dict(r) | {'app_id': None})
    return rows

def _job(conn, job_id: int) -> Dict:
    return dict(conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone())

def _app(conn, app_id: Optional[int]) -> Optional[Dict]:
    if not app_id:
        return None
    r = conn.execute('SELECT * FROM applications WHERE id = ?', (app_id,)).fetchone()
    return dict(r) if r else None

def preview(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None, limit: int=80) -> List[Dict]:
    out = []
    for c in candidates(conn)[:limit]:
        job, app = (_job(conn, c['job_id']), _app(conn, c['app_id']))
        v = check(conn, cfg, job, app, now, ignore_mode=False)
        out.append({'job': job, 'app': app, 'verdict': v, 'method': (app or {}).get('method') or job.get('apply_method')})
    return out

def run_engine(cfg: Config, *, now: Optional[dt.datetime]=None, actor: str='scheduler', smtp_factory=None, imap_factory=None, form_runner: Optional[Callable]=None, conn: Optional[sqlite3.Connection]=None, allow_trial: bool=False) -> Dict:
    summary = {'sent': 0, 'submitted_forms': 0, 'uncertain': 0, 'failed': 0, 'waiting': 0, 'held': 0, 'items': []}
    if cfg.mode != 'auto' and (not allow_trial):
        summary['skipped'] = 'trial mode'
        return summary
    if not _engine_lock.acquire(blocking=False):
        summary['skipped'] = 'already running'
        return summary
    own = conn is None
    conn = conn or connect(cfg.db_path)
    try:
        migrate(conn)
        if not e2e_passed(conn) and (not allow_trial):
            summary['skipped'] = 'end-to-end checks not passed'
            return summary
        for c in candidates(conn):
            now_i = now or dt.datetime.now(dt.timezone.utc)
            job, app = (_job(conn, c['job_id']), _app(conn, c['app_id']))
            v = check(conn, cfg, job, app, now_i, ignore_mode=allow_trial)
            item = {'job_id': job['id'], 'company': job['company'], 'role': job['role_title']}
            if not v.ok:
                summary['held'] += 1
                continue
            if v.waiting:
                summary['waiting'] += 1
                if app and app['state'] != 'ready':
                    with conn:
                        conn.execute("UPDATE applications SET state = 'ready', ready_reason = ?, updated_at = ? WHERE id = ?", (v.waiting, utcnow(), app['id']))
                elif app:
                    with conn:
                        conn.execute('UPDATE applications SET ready_reason = ? WHERE id = ?', (v.waiting, app['id']))
                continue
            method = (app or {}).get('method') or job.get('apply_method')
            if method == 'email':
                res = send_email_application(conn, cfg, app, actor=actor, smtp_factory=smtp_factory, imap_factory=imap_factory)
                item['result'] = res
                summary['sent' if res == 'submitted' else res] += 1
            else:
                from .forms.runner import run_form

                def gate(info, _job=job):
                    a = _app(conn, info['app']['id'])
                    vv = check(conn, cfg, _job, a, dt.datetime.now(dt.timezone.utc) if now is None else now, form_run=info, ignore_mode=allow_trial)
                    if not vv.ok:
                        return '; '.join(vv.reasons)
                    return vv.waiting
                runner = form_runner or run_form
                r = runner(conn, cfg, job['id'], actor=actor, trigger='engine', keep_open=False, submit_gate=gate)
                item['result'] = r.get('status')
                if r.get('status') == 'submitted':
                    summary['submitted_forms'] += 1
                elif r.get('status') == 'uncertain':
                    summary['uncertain'] += 1
                elif r.get('held'):
                    summary['held'] += 1
                    item['held'] = r['held']
            summary['items'].append(item)
        with conn:
            audit.log(conn, actor, 'engine.run', details={k: v for k, v in summary.items() if k != 'items'})
        return summary
    finally:
        if own:
            conn.close()
        _engine_lock.release()

def allow_retry(conn: sqlite3.Connection, app_id: int, actor: str='me') -> None:
    row = conn.execute('SELECT state FROM applications WHERE id = ?', (app_id,)).fetchone()
    if row is None or row[0] != 'failed':
        raise ValueError('Only a failed application can be tried again (uncertain ones never are).')
    _set(conn, app_id, 'draft', 'allowed to try again', actor)
import re as _re

def set_mode(cfg: Config, conn: sqlite3.Connection, mode: str, actor: str='me') -> str:
    if mode not in ('auto', 'trial'):
        raise ValueError("mode is 'auto' or 'trial'")
    if mode == 'auto' and (not e2e_passed(conn)):
        missing = [v['label'] for v in e2e_status(conn).values() if v['passed'] != 1]
        raise ValueError('Auto mode stays off until every end-to-end check passes. Not passed yet: ' + '; '.join(missing))
    text = cfg.source.read_text(encoding='utf-8')
    new, n = _re.subn('(?m)^mode:\\s*\\w+', f'mode: {mode}', text, count=1)
    if n != 1:
        raise ValueError("couldn't find the 'mode:' line in config.yaml")
    cfg.source.write_text(new, encoding='utf-8')
    if mode == 'auto' and (not get_setting(conn, 'auto_since')):
        set_setting(conn, 'auto_since', dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'))
    with conn:
        audit.log(conn, actor, 'settings.mode', details={'mode': mode})
    return f'mode: {mode}'

def set_auto_send_email(cfg: Config, conn: sqlite3.Connection, on: bool, actor: str='me') -> str:
    text = cfg.source.read_text(encoding='utf-8')
    new, n = _re.subn('(?m)^(auto_send_email:\\s*)(true|false)\\b', lambda m: m.group(1) + ('true' if on else 'false'), text, count=1)
    if n != 1:
        raise ValueError("couldn't find the 'auto_send_email:' line in config.yaml")
    cfg.source.write_text(new, encoding='utf-8')
    cfg.auto_send_email = on
    with conn:
        audit.log(conn, actor, 'settings.auto_send_email', details={'on': on})
    return 'Emails are now sent automatically (auto mode, within the window and caps).' if on else 'Emails are now only drafted: you press Send in Gmail.'

def set_auto_open(cfg: Config, conn: sqlite3.Connection, on: bool, actor: str='me') -> str:
    text = cfg.source.read_text(encoding='utf-8')
    new, n = _re.subn('(?m)^([ \\t]+auto_open:\\s*)(true|false)\\b', lambda m: m.group(1) + ('true' if on else 'false'), text, count=1)
    if n != 1:
        raise ValueError("couldn't find the 'auto_open:' line under browser: in config.yaml")
    cfg.source.write_text(new, encoding='utf-8')
    cfg.browser.auto_open = on
    with conn:
        audit.log(conn, actor, 'settings.auto_open', details={'on': on})
    return 'Career-site forms will open in tabs by themselves at ' + ' and '.join(cfg.browser.auto_open_times) + '.' if on else 'Career-site forms no longer open by themselves: use Open below when you want some.'

def set_test_mode(cfg: Config, conn: sqlite3.Connection, on: bool, actor: str='me') -> str:
    text = cfg.source.read_text(encoding='utf-8')
    m = _re.search('(?m)^test_mode:\\s*\\n((?:[ \\t]+.*\\n?)*)', text)
    if not m:
        raise ValueError("couldn't find the test_mode section in config.yaml")
    block = m.group(1)
    nb, n = _re.subn('(?m)^([ \\t]+enabled:\\s*)(true|false)', lambda x: x.group(1) + ('true' if on else 'false'), block, count=1)
    if n != 1:
        raise ValueError("couldn't find test_mode.enabled in config.yaml")
    cfg.source.write_text(text[:m.start(1)] + nb + text[m.end(1):], encoding='utf-8')
    with conn:
        audit.log(conn, actor, 'settings.test_mode', details={'enabled': on})
    return f'test mode {('on' if on else 'off')}'
