from __future__ import annotations
import datetime as dt
import re
import sqlite3
from email import message_from_bytes, policy
from email.utils import getaddresses, parsedate_to_datetime
from typing import Dict, List, Optional, Tuple
from .config import Config
from .db import utcnow
from .mail.imap_client import GmailConnectionError, GmailError
PENDING_STATES = ('draft', 'ready', 'failed')
SLACK = dt.timedelta(minutes=10)

def pending(conn: sqlite3.Connection, app_ids: Optional[List[int]]=None) -> List[Dict]:
    sql = f"SELECT a.*, j.company, j.role_title FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.method = 'email' AND a.state IN ({','.join('?' * len(PENDING_STATES))}) AND a.real_to_address IS NOT NULL"
    args: list = list(PENDING_STATES)
    if app_ids:
        sql += f' AND a.id IN ({','.join('?' * len(app_ids))})'
        args += app_ids
    return [dict(r) for r in conn.execute(sql + ' ORDER BY a.id', args)]

def thread_of(client, message_id: Optional[str]) -> Optional[str]:
    if not message_id or not hasattr(client, 'fetch_full'):
        return None
    try:
        uids = client.search('rfc822msgid:' + message_id.strip().strip('<>'))
        for m in client.fetch_full(uids[:1]):
            return m.get('thread_id')
    except GmailError:
        return None
    return None

def norm_subject(s: str) -> str:
    s = s or ''
    s = re.sub('^\\s*\\[TEST\\s*→[^\\]]*\\]\\s*', '', s, flags=re.I)
    while True:
        t = re.sub('^\\s*(re|fw|fwd)\\s*:\\s*', '', s, flags=re.I)
        if t == s:
            break
        s = t
    s = s.replace('–', '-').replace('—', '-')
    return re.sub('\\s+', ' ', s).strip().lower()

def _system_labels(labels: List[str]) -> set:
    return {lab.lstrip('\\').lower() for lab in labels or [] if lab.startswith('\\')}

def _parse(raw: bytes) -> Dict:
    msg = message_from_bytes(raw, policy=policy.default)
    rcpts = [a.lower() for _, a in getaddresses([str(v) for k in ('To', 'Cc', 'Bcc') for v in msg.get_all(k, [])]) if a]
    try:
        date = parsedate_to_datetime(str(msg.get('Date')))
        date = date.replace(tzinfo=dt.timezone.utc) if date.tzinfo is None else date.astimezone(dt.timezone.utc)
    except (TypeError, ValueError):
        date = None
    files = [p.get_filename() for p in msg.walk() if p.get_filename()]
    return {'recipients': rcpts, 'subject': str(msg.get('Subject', '')), 'date': date, 'message_id': str(msg.get('Message-ID', '')).strip() or None, 'files': files}

def _when(app: Dict) -> dt.datetime:
    return dt.datetime.fromisoformat(app['created_at'])

def _candidates(client, uids: List[str], app: Dict, *, same_subject: bool, taken: Optional[Dict]=None) -> List[Dict]:
    real_to = (app.get('real_to_address') or '').lower()
    taken = taken or {'threads': {}, 'messages': {}}
    out = []
    for m in client.fetch_full(uids):
        system = _system_labels(m.get('labels'))
        if 'sent' not in system or 'draft' in system:
            continue
        if taken['threads'].get(m.get('thread_id'), app['id']) != app['id']:
            continue
        p = _parse(m['raw'])
        if p['message_id'] and taken['messages'].get(p['message_id'], app['id']) != app['id']:
            continue
        if real_to not in p['recipients']:
            continue
        if p['date'] is not None and p['date'] < _when(app) - SLACK:
            continue
        if same_subject and norm_subject(p['subject']) != norm_subject(app.get('subject') or ''):
            continue
        out.append({**m, **p})
    return out

def _pick(cands: List[Dict], cv_name: Optional[str]) -> Dict:
    far = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    return sorted(cands, key=lambda c: (cv_name not in (c['files'] or []), c['date'] or far))[0]

def find_sent(client, app: Dict, cv_name: Optional[str]=None, taken: Optional[Dict]=None) -> Tuple[Optional[Dict], Optional[str]]:
    thread, learned = (app.get('gmail_thread_id'), None)
    mid = (app.get('gmail_message_id') or '').strip()
    if mid:
        uids = client.search('rfc822msgid:' + mid.strip('<>'))
        if uids:
            found = client.fetch_full(uids[:5])
            msgs = list(found)
            hits = [m for m in msgs if 'sent' in _system_labels(m.get('labels'))]
            if not thread:
                thread = learned = next((m.get('thread_id') for m in msgs if m.get('thread_id')), None)
            if hits:
                cands = _candidates(_Replay(hits), [h['uid'] for h in hits], app, same_subject=False, taken=taken)
                if cands:
                    return ({**_pick(cands, cv_name), 'how': 'message-id'}, learned)
    if thread:
        uids = client.search_criteria('X-GM-THRID', str(thread))
        cands = _candidates(client, uids[-20:], app, same_subject=False, taken=taken)
        if cands:
            return ({**_pick(cands, cv_name), 'how': 'thread'}, learned)
    real_to = (app.get('real_to_address') or '').lower()
    after = (_when(app) - dt.timedelta(days=1)).strftime('%Y/%m/%d')
    uids = client.search(f'in:sent to:{real_to} after:{after}')
    cands = _candidates(client, uids[-20:], app, same_subject=True, taken=taken)
    if cands:
        return ({**_pick(cands, cv_name), 'how': 'recipient + subject + date'}, learned)
    return (None, learned)

class _Replay:

    def __init__(self, msgs):
        self.msgs = msgs

    def fetch_full(self, uids):
        return [m for m in self.msgs if m['uid'] in uids]

def check_sent(conn: sqlite3.Connection, cfg: Config, client, *, actor: str='scheduler', dry_run: bool=False, app_ids: Optional[List[int]]=None) -> Dict:
    from .emails import mark_sent
    apps = pending(conn, app_ids)
    out: Dict = {'checked': len(apps), 'marked': [], 'threads_learned': 0, 'errors': [], 'dry_run': dry_run}
    taken: Dict = {'threads': {}, 'messages': {}}
    for r in conn.execute("SELECT id, gmail_thread_id, gmail_message_id FROM applications WHERE method = 'email'"):
        if r['gmail_thread_id']:
            taken['threads'][r['gmail_thread_id']] = r['id']
        if r['gmail_message_id']:
            taken['messages'][r['gmail_message_id']] = r['id']
    for app in apps:
        try:
            hit, learned = find_sent(client, app, cfg.cv_file_name, taken)
        except GmailConnectionError:
            raise
        except GmailError as exc:
            out['errors'].append(f'{app.get('company')}: {exc}')
            continue
        if learned and (not dry_run):
            with conn:
                conn.execute('UPDATE applications SET gmail_thread_id = ?, updated_at = ? WHERE id = ? AND gmail_thread_id IS NULL', (learned, utcnow(), app['id']))
        out['threads_learned'] += 1 if learned else 0
        if learned:
            taken['threads'].setdefault(learned, app['id'])
        if hit is None:
            continue
        for key, val in (('threads', hit.get('thread_id')), ('messages', hit.get('message_id'))):
            if val:
                taken[key].setdefault(val, app['id'])
        sent_at = (hit['date'] or dt.datetime.now(dt.timezone.utc)).isoformat(timespec='seconds')
        cv_attached = bool(cfg.cv_file_name and cfg.cv_file_name in (hit['files'] or []))
        item = {'application_id': app['id'], 'company': app.get('company'), 'role': app.get('role_title'), 'to': app['real_to_address'], 'matched_by': hit['how'], 'sent_at': sent_at, 'cv_attached': cv_attached, 'was': app['state']}
        if not dry_run:
            try:
                mark_sent(conn, cfg, app_id=app['id'], message_id=hit.get('message_id'), thread_id=hit.get('thread_id'), sent_at=sent_at, actor=actor, note=f'sent by you from Gmail (found in Sent: {hit['how']})', action='application.sent_found', details={'matched_by': hit['how'], 'cv_attached': cv_attached, 'was': app['state'], 'gmail_msgid': hit.get('gmail_msgid')})
            except ValueError:
                continue
        out['marked'].append(item)
    return out

def check_now(conn: sqlite3.Connection, cfg: Config, *, actor: str='me', dry_run: bool=False, client_factory=None) -> Dict:
    from .mail.imap_client import GmailAuthError, GmailIMAP, has_credentials
    if cfg.gmail is None or not has_credentials(cfg.account_credentials(cfg.gmail.primary)):
        raise GmailAuthError('The main Gmail account has no app password yet (secrets/gmail.env).')
    factory = client_factory or (lambda c, acct: GmailIMAP(c, acct))
    with factory(cfg, cfg.gmail.primary) as client:
        return check_sent(conn, cfg, client, actor=actor, dry_run=dry_run)

def describe(s: Dict) -> str:
    n = len(s.get('marked') or [])
    word = 'would be marked' if s.get('dry_run') else 'marked'
    return f'{n} email application{('' if n == 1 else 's')} you sent from Gmail {word} as sent ({s.get('checked', 0)} checked)' + (f'; problems: {'; '.join(s['errors'])}' if s.get('errors') else '')
