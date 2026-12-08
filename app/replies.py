from __future__ import annotations
import datetime as dt
import re
import sqlite3
from typing import Dict, List, Optional, Tuple
from bs4 import BeautifulSoup
from . import audit
from .config import Config
from .db import utcnow
from .mail.message import AlertEmail, parse_email
FREE_MAIL = re.compile('@(gmail|googlemail|yahoo|ymail|outlook|hotmail|live|rediffmail|rediff|icloud|me|aol|proton|protonmail|zoho)\\.', re.I)
LOOKBACK_DAYS = 60
KIND_LABEL = {'rejection': 'Rejection', 'interview': 'Interview', 'assessment': 'Assessment', 'info_request': 'Info request', 'confirmation': 'Confirmation', 'other': 'Other'}
_KINDS: List[Tuple[str, re.Pattern]] = [('rejection', re.compile("unfortunately|not (be )?(moving|proceed\\w*) (forward|ahead|further)|regret to|other candidates|not (been )?shortlisted|position (has been |is )?(filled|closed)|decided (to|not to) (move|go|proceed)|not (been )?selected|won'?t be (moving|proceeding)|no longer (being )?considered|unable to (move|offer)", re.I)), ('assessment', re.compile('assessment|assignment|test link|case study|aptitude|online test|hackerrank|mettl|codility|take[- ]home|psychometric', re.I)), ('interview', re.compile('interview|schedul\\w* (a |the )?(call|discussion|meeting|chat)|available (for|to) (a )?(call|discussion|chat)|time ?slot|calendar invite|meet\\.google|zoom\\.us|teams\\.microsoft|shortlisted', re.I)), ('info_request', re.compile('(could|can|would) you (please |kindly )?(share|send|provide|confirm)|(please|kindly) (share|send|provide|confirm|fill)|current ctc|expected ctc|notice period\\?|documents? (required|needed)', re.I)), ('confirmation', re.compile('application (was |has been )?(sent|received|submitted)|thank(s| you) for (applying|your application|your interest)|we have received your|you applied|your application to', re.I))]

def classify(subject: str, text: str) -> str:
    blob = f'{subject}\n{text}'
    for kind, rx in _KINDS:
        if rx.search(blob):
            return kind
    return 'other'

def _plain(email: AlertEmail) -> str:
    if email.text.strip():
        return email.text
    return BeautifulSoup(email.html or '', 'html.parser').get_text(' ')

def _snippet(text: str, n: int=280) -> str:
    s = re.sub('\\s+', ' ', text or '').strip()
    return s[:n] + ('…' if len(s) > n else '')

def _norm(name: str) -> str:
    name = re.sub('\\(hiring for ([^)]*)\\)', ' \\1 ', name or '', flags=re.I)
    name = re.sub('\\b(pvt|private|ltd|limited|llp|inc|india|the|co)\\b\\.?', ' ', name.lower())
    return re.sub('[^a-z0-9]+', ' ', name).strip()

def _company_names(company: str) -> List[str]:
    out = []
    m = re.search('^(.*?)\\s*\\(hiring for ([^)]+)\\)', company or '', re.I)
    parts = [m.group(1), m.group(2)] if m else [company or '']
    for p in parts:
        n = _norm(p)
        if len(n) >= 4 and n not in out:
            out.append(n)
    return out

def tracked_applications(conn: sqlite3.Connection, now: Optional[dt.datetime]=None) -> List[Dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=LOOKBACK_DAYS)).isoformat(timespec='seconds')
    return [dict(r) for r in conn.execute("SELECT a.*, j.company, j.role_title, j.platform FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state = 'submitted' AND COALESCE(a.sent_at, a.created_at) >= ?", (since,))]

def build_queries(apps: List[Dict], own: List[str], days: int=LOOKBACK_DAYS) -> List[str]:
    senders, subjects = ([], [])
    for a in apps:
        if a['method'] == 'email' and a.get('real_to_address'):
            addr = a['real_to_address'].lower()
            senders.append(addr)
            if not FREE_MAIL.search(addr):
                senders.append('@' + addr.split('@')[-1])
        elif a['method'] != 'email':
            for n in _company_names(a.get('company') or ''):
                subjects.append(f'"{n}"')
    mine = ' '.join((f'-from:{x}' for x in own))
    out = []
    for i in range(0, len(senders), 12):
        out.append(f'from:({' OR '.join(dict.fromkeys(senders[i:i + 12]))}) newer_than:{days}d {mine}'.strip())
    for i in range(0, len(subjects), 8):
        out.append(f'subject:({' OR '.join(dict.fromkeys(subjects[i:i + 8]))}) (application OR applied OR interview OR assessment OR shortlisted OR candidature) newer_than:{days}d {mine}'.strip())
    return out

def match_application(email: AlertEmail, apps: List[Dict]) -> Tuple[Optional[Dict], Optional[str]]:
    sender = email.sender.lower()
    domain = sender.split('@')[-1]
    subject = _norm(email.subject)
    after = lambda a: email.date >= dt.datetime.fromisoformat(a.get('sent_at') or a['created_at']) - dt.timedelta(hours=1)
    for a in apps:
        if a['method'] == 'email' and (a.get('real_to_address') or '').lower() == sender and after(a):
            return (a, 'address')
    for a in apps:
        to = (a.get('real_to_address') or '').lower()
        if a['method'] == 'email' and to and (not FREE_MAIL.search(to)) and (to.split('@')[-1] == domain) and after(a):
            return (a, 'domain')
    for a in apps:
        if a['method'] != 'email' and after(a):
            for n in _company_names(a.get('company') or ''):
                if re.search('(?<![a-z0-9])' + re.escape(n) + '(?![a-z0-9])', subject):
                    return (a, 'company in subject')
    return (None, None)

def store_reply(conn: sqlite3.Connection, email: AlertEmail, account: str, app: Optional[Dict], matched_by: Optional[str], actor: str) -> Optional[int]:
    if conn.execute('SELECT 1 FROM replies WHERE gmail_msgid = ?', (email.gmail_msgid,)).fetchone():
        return None
    text = _plain(email)
    kind = classify(email.subject, text)
    received = email.date.isoformat(timespec='seconds')
    with conn:
        rid = conn.execute('INSERT INTO replies (gmail_msgid, account, application_id, job_id, from_addr, from_name, subject, snippet, received_at, kind, matched_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (email.gmail_msgid, account, app['id'] if app else None, app['job_id'] if app else None, email.sender, email.sender_name, email.subject, _snippet(text), received, kind, matched_by, utcnow())).lastrowid
        if app:
            conn.execute('UPDATE applications SET last_reply_kind = ?, last_reply_at = ?, updated_at = ? WHERE id = ? AND (last_reply_at IS NULL OR last_reply_at <= ?)', (kind, received, utcnow(), app['id'], received))
            if kind not in ('confirmation', 'other') and app.get('followup_state') is None:
                conn.execute("UPDATE applications SET followup_state = 'not_needed' WHERE id = ?", (app['id'],))
        audit.log(conn, actor, 'reply.found', 'reply', rid, {'application_id': app['id'] if app else None, 'kind': kind, 'from': email.sender, 'subject': email.subject[:120], 'matched_by': matched_by})
    return rid

def scan_replies(conn: sqlite3.Connection, cfg: Config, client, *, actor: str='scheduler', now: Optional[dt.datetime]=None, found: Optional[list]=None) -> Dict:
    apps = tracked_applications(conn, now)
    summary = {'checked': 0, 'new': 0, 'by_kind': {}}
    if not apps:
        return summary
    own = sorted({a.address.lower() for a in cfg.gmail.accounts} | {cfg.addresses.send_from.lower()})
    known_alerts = {r[0] for r in conn.execute("SELECT gmail_msgid FROM alert_emails WHERE status = 'parsed'")}
    seen_uids = set()
    for q in build_queries(apps, own):
        uids = [u for u in client.search(q) if u not in seen_uids]
        seen_uids.update(uids)
        for uid, msgid, raw in client.fetch(uids[-100:]):
            summary['checked'] += 1
            if msgid in known_alerts:
                continue
            email = parse_email(raw, gmail_msgid=msgid, uid=uid)
            if email.sender.lower() in own:
                continue
            app, how = match_application(email, apps)
            if app is None:
                continue
            rid = store_reply(conn, email, client.account.name, app, how, actor)
            if rid:
                summary['new'] += 1
                if found is not None:
                    found.append({'reply_id': rid, 'raw': raw})
                kind = conn.execute('SELECT kind FROM replies WHERE gmail_msgid = ?', (msgid,)).fetchone()[0]
                summary['by_kind'][kind] = summary['by_kind'].get(kind, 0) + 1
    return summary
