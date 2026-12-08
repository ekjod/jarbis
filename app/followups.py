from __future__ import annotations
import datetime as dt
import email.policy
import email.utils
import json
import re
import sqlite3
from email.message import EmailMessage
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo
from . import audit
from .config import Config
from .db import utcnow
from .emails import load_email_rules, salutation

def due(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> List[Dict]:
    if not cfg.follow_up.enabled:
        return []
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(days=cfg.follow_up.after_days)).isoformat(timespec='seconds')
    return [dict(r) for r in conn.execute("SELECT a.*, j.role_title, j.company, j.jd_text, j.apply_email FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.method = 'email' AND a.state = 'submitted' AND a.followup_state IS NULL AND a.sent_at IS NOT NULL AND a.sent_at <= ? AND NOT EXISTS (SELECT 1 FROM replies r WHERE r.application_id = a.id AND r.kind NOT IN ('confirmation'))", (cutoff,))]

def _role_company(app: Dict) -> (str, str):
    subj = re.sub('^\\[TEST[^\\]]*\\]\\s*', '', app.get('subject') or '')
    m = re.match('^Application:\\s*(.+),\\s*([^,]+?)\\s+–\\s+[^–,]+$', subj)
    if m:
        return (m.group(1).strip(), m.group(2).strip())
    return ((app.get('role_title') or 'the').strip(), (app.get('company') or 'your team').strip())

def compose(app: Dict, cfg: Config, rules: Dict) -> Dict:
    role, company = _role_company(app)
    sent = dt.datetime.fromisoformat(app['sent_at']).astimezone(ZoneInfo(cfg.timezone))
    body_main = rules['follow_up'].format(role=role, company=company, sent_date=f'{sent.day} {sent:%B}')
    greet = salutation(app.get('real_to_address'), app.get('jd_text') or '')
    subject = re.sub('^\\[TEST[^\\]]*\\]\\s*', '', app.get('subject') or f'Application: {role}, {company}')
    return {'subject': 'Re: ' + subject, 'body': '\n'.join([greet, '', body_main, '', rules['signature']]), 'role': role, 'company': company}

def _original_headers(client, app: Dict) -> Dict[str, Optional[str]]:
    ref = (app.get('gmail_message_id') or '').strip()
    if not ref:
        return {'message_id': None}
    if re.fullmatch('[0-9a-f]{12,20}', ref):
        uids = client.search_criteria('X-GM-MSGID', str(int(ref, 16)))
    else:
        uids = client.search('rfc822msgid:' + ref.strip('<>'))
    for _uid, _msgid, raw in client.fetch(uids[:1]):
        from email import message_from_bytes
        msg = message_from_bytes(raw, policy=email.policy.default)
        return {'message_id': str(msg.get('Message-ID', '')).strip() or None, 'references': str(msg.get('References', '')).strip() or None}
    return {'message_id': None}

def create_followups(conn: sqlite3.Connection, cfg: Config, client, *, actor: str='scheduler', now: Optional[dt.datetime]=None) -> Dict:
    todo = due(conn, cfg, now)
    out = {'due': len(todo), 'drafted': 0, 'items': []}
    if not todo:
        return out
    rules = load_email_rules(cfg)
    drafts_box = client.drafts_mailbox()
    for app in todo:
        comp = compose(app, cfg, rules)
        hdr = _original_headers(client, app)
        real_to = app.get('real_to_address') or app.get('to_address')
        to_addr = cfg.test_mode.email_recipient if cfg.test_mode.enabled else real_to
        msg = EmailMessage(policy=email.policy.SMTP)
        msg['From'] = f'{cfg.person.name} <{cfg.addresses.send_from}>'
        msg['To'] = to_addr
        msg['Subject'] = (f'[TEST → {real_to}] ' if cfg.test_mode.enabled else '') + comp['subject']
        msg['Date'] = email.utils.formatdate(localtime=True)
        msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
        if hdr.get('message_id'):
            msg['In-Reply-To'] = hdr['message_id']
            msg['References'] = ' '.join((x for x in (hdr.get('references'), hdr['message_id']) if x))
        msg.set_content(comp['body'])
        client.append_draft(drafts_box, msg.as_bytes())
        stamp = utcnow()
        with conn:
            conn.execute("UPDATE applications SET followup_state = 'draft', followup_at = ?, followup_message_id = ?, updated_at = ? WHERE id = ?", (stamp, msg['Message-ID'], stamp, app['id']))
            audit.log(conn, actor, 'application.followup_draft', 'application', app['id'], {'to': to_addr, 'real_to': real_to, 'subject': comp['subject'], 'threaded': bool(hdr.get('message_id'))})
        out['drafted'] += 1
        out['items'].append({'application_id': app['id'], 'to': to_addr, 'subject': comp['subject'], 'body': comp['body'], 'threaded': bool(hdr.get('message_id'))})
    return out

def mark_followup_sent(conn: sqlite3.Connection, app_id: int, actor: str='me') -> None:
    row = conn.execute('SELECT followup_state FROM applications WHERE id = ?', (app_id,)).fetchone()
    if row is None or row[0] != 'draft':
        raise ValueError('That application has no follow-up draft waiting.')
    with conn:
        conn.execute("UPDATE applications SET followup_state = 'sent', updated_at = ? WHERE id = ?", (utcnow(), app_id))
        audit.log(conn, actor, 'application.followup_sent', 'application', app_id, {})
