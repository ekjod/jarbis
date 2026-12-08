from __future__ import annotations
import collections
import datetime as dt
import email.policy
import email.utils
import json
import re
import smtplib
import sqlite3
from email.message import EmailMessage
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo
from . import audit, byhand
from .config import Config
from .db import utcnow
from .mail.imap_client import GmailAuthError, GmailError, _ssl_context, read_credentials
from .replies import KIND_LABEL
DASHBOARD = 'http://127.0.0.1:8000'

def _day_bounds(cfg: Config, day: Optional[dt.date]=None) -> Tuple[str, str, dt.date]:
    tz = ZoneInfo(cfg.timezone)
    day = day or dt.datetime.now(tz).date()
    start = dt.datetime.combine(day, dt.time(0, 0), tz).astimezone(dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    return (start.isoformat(timespec='seconds'), end.isoformat(timespec='seconds'), day)

def _reason(r: str) -> str:
    r = re.sub('\\s*\\(.*$', '', r or '').strip()
    return re.sub('^fit \\d+ is below \\d+$', 'low fit', r)

def collect(conn: sqlite3.Connection, cfg: Config, day: Optional[dt.date]=None) -> Dict:
    start, end, day = _day_bounds(cfg, day)
    d: Dict = {'day': day.isoformat()}

    def count(sql: str, *args) -> int:
        return conn.execute(sql, args).fetchone()[0]
    by_hand = tuple(cfg.manual_list.platforms) or ('linkedin',)
    marks = ','.join('?' * len(by_hand))
    d['sent_today'] = {'email': count("SELECT COUNT(*) FROM applications WHERE method = 'email' AND state = 'submitted' AND sent_at >= ? AND sent_at < ?", start, end), 'by_hand': count(f"SELECT COUNT(*) FROM applications WHERE method IN ({marks}) AND state = 'submitted' AND sent_at >= ? AND sent_at < ?", *by_hand, start, end), 'drafts': count("SELECT COUNT(*) FROM applications WHERE method = 'email' AND created_at >= ? AND created_at < ?", start, end)}
    d['total'] = {'email': count("SELECT COUNT(*) FROM applications WHERE method = 'email' AND state = 'submitted'"), 'by_hand': count(f"SELECT COUNT(*) FROM applications WHERE method IN ({marks}) AND state = 'submitted'", *by_hand)}
    new = [dict(r) for r in conn.execute('SELECT fit_decision, fit_reasons FROM jobs WHERE created_at >= ? AND created_at < ?', (start, end))]
    d['jobs_new'] = len(new)
    d['jobs_by_decision'] = dict(collections.Counter((j['fit_decision'] or 'unscored' for j in new)))
    skips = collections.Counter()
    for j in new:
        if j['fit_decision'] == 'skip':
            reasons = json.loads(j['fit_reasons'] or '[]')
            skips[_reason(reasons[0]) if reasons else 'low fit'] += 1
    d['skip_reasons'] = skips.most_common(6)
    hurdles: List[Dict] = []
    for r in conn.execute("SELECT a.created_at, a.hurdle_at, a.hurdle_type, a.hurdle_reason, a.hurdle_action, a.hurdle_link, a.state, j.company, j.role_title, j.source_url FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state IN ('blocked', 'uncertain') ORDER BY COALESCE(a.hurdle_at, a.created_at)"):
        hurdles.append({'since': r['hurdle_at'] or r['created_at'], 'company': r['company'], 'role': r['role_title'], 'what': 'uncertain submit' if r['state'] == 'uncertain' else r['hurdle_type'] or 'blocked', 'action': r['hurdle_action'] or r['hurdle_reason'] or '', 'link': r['hurdle_link'] or r['source_url']})
    for r in conn.execute("SELECT a.id, a.updated_at, j.company, j.role_title FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.method != 'email' AND a.state = 'draft' ORDER BY a.updated_at"):
        hurdles.append({'since': r['updated_at'], 'company': r['company'], 'role': r['role_title'], 'what': 'form filled, not submitted', 'action': "check the filled form and submit it yourself (Fill it again and leave it open), then press 'I submitted it myself'", 'link': f'{DASHBOARD}/applications/{r['id']}/form'})
    for r in conn.execute("SELECT a.created_at, a.real_to_address, j.company, j.role_title FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.method = 'email' AND a.state = 'draft' ORDER BY a.created_at"):
        hurdles.append({'since': r['created_at'], 'company': r['company'], 'role': r['role_title'], 'what': 'email draft waiting', 'action': f"check the draft in Gmail, send it to {r['real_to_address']}, then press 'I sent this' on Applications", 'link': f'{DASHBOARD}/applications'})
    for r in conn.execute("SELECT a.followup_at, a.real_to_address, j.company, j.role_title FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.followup_state = 'draft' ORDER BY a.followup_at"):
        hurdles.append({'since': r['followup_at'], 'company': r['company'], 'role': r['role_title'], 'what': 'follow-up draft waiting', 'action': f'send the follow-up draft in Gmail to {r['real_to_address']}', 'link': f'{DASHBOARD}/applications'})
    hurdles.sort(key=lambda h: h['since'] or '')
    d['hurdles'] = hurdles
    p = byhand.progress(conn, cfg)
    d['by_hand_list'] = {'done': p['done'], 'total': p['total'] or min(p['per_day'], p['waiting']), 'applied': p['applied']}
    d['review_list'] = count("SELECT COUNT(*) FROM jobs WHERE fit_decision = 'review' AND status = 'new'")
    from .forms.questions import open_groups
    d['questions'] = [{'text': g['text'], 'unblocks': len(g['applications'])} for g in open_groups(conn)]
    d['replies'] = [dict(r) for r in conn.execute('SELECT r.kind, r.from_addr, r.subject, j.company, j.role_title FROM replies r LEFT JOIN jobs j ON j.id = r.job_id WHERE r.received_at >= ? AND r.received_at < ? ORDER BY r.received_at', (start, end))]
    d['failed'] = count("SELECT COUNT(*) FROM applications WHERE state IN ('failed', 'uncertain')")
    d['run_errors'] = [dict(r) for r in conn.execute("SELECT started_at, summary FROM scheduler_runs WHERE status = 'error' AND started_at >= ? AND started_at < ?", (start, end))]
    d['runs_ok'] = count("SELECT COUNT(*) FROM scheduler_runs WHERE status = 'ok' AND started_at >= ? AND started_at < ?", start, end)
    try:
        row = conn.execute('SELECT COUNT(*), COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE ts >= ? AND ts < ?', (start, end)).fetchone()
        d['claude'] = {'calls': row[0], 'usd': row[1]}
    except sqlite3.Error:
        d['claude'] = {'calls': 0, 'usd': 0.0}
    d['updates'] = review_updates(cfg, start, end)
    return d

def render(d: Dict, cfg: Config) -> Tuple[str, str]:
    tz = ZoneInfo(cfg.timezone)
    day = dt.date.fromisoformat(d['day'])
    loc = lambda iso: dt.datetime.fromisoformat(iso).astimezone(tz).strftime('%d %b, %H:%M') if iso else ''
    s, t = (d['sent_today'], d['total'])
    subject = f'Jarbis · {day.strftime('%a %d %b')}: {s['email'] + s['by_hand']} applied · {d['jobs_new']} new jobs · {len(d['replies'])} replies · {len(d['hurdles'])} to do'
    L: List[str] = [f'Your job search today, {day.strftime('%A %d %B %Y')}', '']
    L += ['APPLICATIONS', f'- Today: {s['email']} by email · {s['by_hand']} by hand · {s['drafts']} email drafts saved', f'- In total: {t['email']} by email · {t['by_hand']} by hand', '- Google Forms and career sites: not automated yet', '']
    dec = d['jobs_by_decision']
    L += ['NEW JOBS', f'- {d['jobs_new']} found: {dec.get('apply', 0)} to apply · {dec.get('review', 0)} to review · {dec.get('skip', 0)} skipped']
    if d['skip_reasons']:
        L.append('- Skipped because: ' + ' · '.join((f'{r} ({n})' for r, n in d['skip_reasons'])))
    L.append(f'- LNI list (LinkedIn, Naukri, iimjobs): {d['by_hand_list']['done']} of {d['by_hand_list']['total']} done today ({d['by_hand_list']['applied']} applied) · Review list: {d['review_list']} jobs')
    L.append('')
    L.append(f'TO DO ({len(d['hurdles'])}, oldest first)')
    if d['hurdles']:
        for h in d['hurdles'][:25]:
            L.append(f'- {h['company'] or '?'} · {h['role'] or '?'} · {h['what']} (since {loc(h['since'])}): {h['action']}')
    else:
        L.append('- Nothing waiting for you.')
    L.append('')
    L.append(f'QUESTIONS WAITING FOR YOUR ANSWERS ({len(d['questions'])})')
    if d['questions']:
        for q in d['questions'][:20]:
            L.append(f'- "{q['text'][:120]}" · would unblock {q['unblocks']} application{('' if q['unblocks'] == 1 else 's')}')
        L.append('  Answer them on the Questions page.')
    else:
        L.append('- none')
    L.append('')
    L.append(f'REPLIES FROM RECRUITERS TODAY ({len(d['replies'])})')
    if d['replies']:
        for r in d['replies']:
            L.append(f'- {KIND_LABEL.get(r['kind'], r['kind'])}: {r['company'] or r['from_addr']} · {r['role_title'] or ''} · "{(r['subject'] or '')[:90]}"')
    else:
        L.append('- None today.')
    if d.get('updates'):
        L.append('')
        L.append(f'ASSISTANT UPDATES TODAY ({len(d['updates'])}), from the hurdle review')
        for u in d['updates']:
            L.append(f'- {loc(u['at'])}: {u['summary'][:300]}')
    L.append('')
    L.append('CHECKS')
    L.append(f'- Failed or uncertain applications: {d['failed']}')
    L.append(f'- Automatic runs today: {d['runs_ok']} ok, {len(d['run_errors'])} with errors')
    if d.get('claude', {}).get('calls'):
        L.append(f'- Claude (form answers): {d['claude']['calls']} calls, ${d['claude']['usd']:.2f} today')
    for e in d['run_errors'][:5]:
        L.append(f'  · {loc(e['started_at'])}: {(e['summary'] or '')[:140]}')
    L += ['', f'Dashboard: {DASHBOARD} (open while Jarbis is running on your Mac)', 'Trial mode: the assistant saves drafts; it sends nothing to employers by itself.']
    return (subject, '\n'.join(L))

def review_updates(cfg: Config, start: str, end: str) -> List[Dict]:
    path = cfg.db_path.parent / 'review' / 'updates.jsonl'
    out = []
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                u = json.loads(line)
            except ValueError:
                continue
            if start <= str(u.get('at', '')) < end and u.get('summary'):
                out.append(u)
    except OSError:
        pass
    return out

def recipient(cfg: Config) -> str:
    return cfg.test_mode.email_recipient if cfg.test_mode.enabled else cfg.addresses.daily_summary_to

def _own_addresses(cfg: Config) -> set:
    own = {cfg.addresses.send_from, cfg.addresses.daily_summary_to}
    if cfg.gmail:
        own |= {a.address for a in cfg.gmail.accounts}
    return {a.lower() for a in own}

def send_summary(conn: sqlite3.Connection, cfg: Config, *, trigger: str='manual', dry_run: bool=False, smtp_factory=None, day: Optional[dt.date]=None) -> Dict:
    d = collect(conn, cfg, day)
    subject, body = render(d, cfg)
    to = recipient(cfg)
    if to.lower() not in _own_addresses(cfg):
        raise GmailError(f"The summary only goes to your own address, and {to} isn't one of them.")
    status, error = ('preview', None) if dry_run else ('sent', None)
    if not dry_run:
        try:
            address, password = read_credentials(cfg.account_credentials(cfg.gmail.primary))
            msg = EmailMessage(policy=email.policy.SMTP)
            msg['From'] = f'Jarbis <{address}>'
            msg['To'] = to
            msg['Subject'] = subject
            msg['Date'] = email.utils.formatdate(localtime=True)
            msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
            msg.set_content(body)
            factory = smtp_factory or (lambda host: smtplib.SMTP_SSL(host, 465, context=_ssl_context(), timeout=30))
            with factory(cfg.gmail.smtp_host) as smtp:
                smtp.login(address, password)
                smtp.send_message(msg, from_addr=address, to_addrs=[to])
        except smtplib.SMTPAuthenticationError as exc:
            status, error = ('error', f'Gmail refused the login for sending: {exc}')
        except (OSError, smtplib.SMTPException, GmailAuthError) as exc:
            status, error = ('error', f'Could not send the summary: {exc}')
    with conn:
        sid = conn.execute('INSERT INTO summaries (day, trigger, to_addr, subject, body, status, error, created_at) VALUES (?,?,?,?,?,?,?,?)', (d['day'], trigger, to, subject, body, status, error, utcnow())).lastrowid
        if not dry_run:
            audit.log(conn, 'scheduler' if trigger == 'schedule' else 'me', 'summary.send', 'summary', sid, {'to': to, 'status': status, 'error': error})
    return {'id': sid, 'status': status, 'error': error, 'to': to, 'subject': subject, 'body': body}

def summary_due(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> bool:
    tz = ZoneInfo(cfg.timezone)
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    at = dt.datetime.combine(now.date(), dt.time.fromisoformat(cfg.schedule.summary_time), tz)
    if now < at:
        return False
    sent = conn.execute("SELECT 1 FROM summaries WHERE day = ? AND trigger = 'schedule' AND status = 'sent'", (now.date().isoformat(),)).fetchone()
    tried = conn.execute("SELECT COUNT(*) FROM summaries WHERE day = ? AND trigger = 'schedule'", (now.date().isoformat(),)).fetchone()[0]
    if sent or tried >= 3:
        return False
    last = conn.execute("SELECT created_at FROM summaries WHERE day = ? AND trigger = 'schedule' ORDER BY id DESC LIMIT 1", (now.date().isoformat(),)).fetchone()
    return last is None or dt.datetime.fromisoformat(last[0]) <= now.astimezone(dt.timezone.utc) - dt.timedelta(minutes=15)
