from __future__ import annotations
import email.policy
import email.utils
import re
import secrets as _secrets
import sqlite3
from email.message import EmailMessage
from typing import Callable, Dict, List, Optional
from . import audit
from .config import Config
from .db import utcnow
KIND_WORD = {'interview': 'Interview', 'assessment': 'Assessment'}
TRANSPORT = None

def topic(cfg: Config) -> str:
    p = cfg.resolve(cfg.alerts.topic_file)
    if not p.is_file():
        return ''
    t = p.read_text(encoding='utf-8').strip()
    return t if re.fullmatch('[A-Za-z0-9_-]{16,64}', t) else ''

def make_topic(cfg: Config) -> str:
    p = cfg.resolve(cfg.alerts.topic_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    t = 'jarbis-' + _secrets.token_urlsafe(18).replace('_', 'x').replace('-', 'y')
    p.write_text(t + '\n', encoding='utf-8')
    try:
        p.chmod(384)
    except OSError:
        pass
    return t

def subscribe_url(cfg: Config) -> str:
    t = topic(cfg)
    return f'{cfg.alerts.ntfy_server.rstrip('/')}/{t}' if t else ''

def push(cfg: Config, title: str, body: str, click: str='', transport=None) -> None:
    import httpx
    t = topic(cfg)
    if not t:
        raise RuntimeError("phone alerts aren't set up (Settings → Phone alerts)")
    data = {'topic': t, 'title': title, 'message': body, 'priority': 4, 'tags': ['briefcase']}
    if click:
        data['click'] = click
    with httpx.Client(timeout=15, transport=transport or TRANSPORT) as c:
        r = c.post(cfg.alerts.ntfy_server.rstrip('/') + '/', json=data)
    if r.status_code >= 300:
        raise RuntimeError(f'ntfy answered {r.status_code}')

def email_self(cfg: Config, subject: str, body: str, smtp_factory=None) -> None:
    import smtplib
    from .mail.imap_client import read_credentials
    from .summary import _ssl_context, recipient
    address, password = read_credentials(cfg.account_credentials(cfg.gmail.primary))
    msg = EmailMessage(policy=email.policy.SMTP)
    msg['From'] = f'Jarbis <{address}>'
    msg['To'] = recipient(cfg)
    msg['Subject'] = subject
    msg['Date'] = email.utils.formatdate(localtime=True)
    msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
    msg['X-Priority'] = '1'
    msg['Importance'] = 'high'
    msg.set_content(body)
    factory = smtp_factory or (lambda host: smtplib.SMTP_SSL(host, 465, context=_ssl_context(), timeout=30))
    with factory(cfg.gmail.smtp_host) as smtp:
        smtp.login(address, password)
        smtp.send_message(msg, from_addr=address, to_addrs=[recipient(cfg)])

def notify(cfg: Config, title: str, body: str, click: str='', *, smtp_factory=None, transport=None) -> str:
    how, problems = ([], [])
    if topic(cfg):
        try:
            push(cfg, title, body, click, transport=transport)
            how.append('push')
        except Exception as exc:
            problems.append(f'push: {exc}'[:120])
    if not how and cfg.alerts.email_fallback and (cfg.gmail is not None):
        try:
            email_self(cfg, f'[Jarbis] {title}', body + (f'\n\nOpen Jarbis: {click}' if click else ''), smtp_factory=smtp_factory)
            how.append('email')
        except Exception as exc:
            problems.append(f'email: {exc}'[:120])
    return '+'.join(how) if how else 'failed: ' + '; '.join(problems or ['no way to alert set up'])

def _first_name(name: str) -> str:
    parts = [p for p in re.split('[\\s,]+', (name or '').strip()) if p]
    if not parts:
        return ''
    first = parts[0].strip('\'"')
    if not re.fullmatch('[A-Z][a-z]{1,20}', first) or first.lower() in ('team', 'hr', 'talent', 'careers', 'recruitment', 'recruiting', 'hiring', 'noreply', 'no', 'the'):
        return ''
    return first

def reply_body(cfg: Config, kind: str, name: str, role: str, company: str, signature: str) -> str:
    greet = f'Dear {_first_name(name)},' if _first_name(name) else 'Dear Hiring Team,'
    what = f'the {role} role at {company}' if role and company else f'the role at {company}' if company else 'the role'
    if kind == 'assessment':
        middle = f"Thank you for sharing the assessment for {what}. I'll complete it within the timeline you've given. {cfg.alerts.availability.rstrip('.')} if a call would help."
    else:
        middle = f"Thank you for getting in touch about {what}. I'd be glad to take this forward. {cfg.alerts.availability} Please let me know the slot that works best and I'll confirm."
    return f'{greet}\n\n{middle}\n\n{signature.strip()}\n'

def _signature(cfg: Config) -> str:
    try:
        from .emails import load_email_rules
        sig = (load_email_rules(cfg) or {}).get('signature')
        if sig:
            return str(sig)
    except Exception:
        pass
    return 'Regards,'

def make_reply_draft(cfg: Config, client, raw: bytes, kind: str, role: str, company: str) -> str:
    from email import message_from_bytes
    orig = message_from_bytes(raw, policy=email.policy.default)
    to = email.utils.parseaddr(str(orig.get('Reply-To') or orig.get('From') or ''))
    name, addr = to
    if not addr or '@' not in addr:
        raise ValueError('the reply has no address to answer')
    msg = EmailMessage(policy=email.policy.SMTP)
    msg['From'] = cfg.addresses.send_from
    msg['To'] = cfg.test_mode.email_recipient if cfg.test_mode.enabled else email.utils.formataddr((name, addr))
    subj = str(orig.get('Subject') or '').strip()
    msg['Subject'] = subj if subj.lower().startswith('re:') else f'Re: {subj}' if subj else 'Re: your message'
    msg['Date'] = email.utils.formatdate(localtime=True)
    msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
    mid = str(orig.get('Message-ID') or '').strip()
    if mid:
        msg['In-Reply-To'] = mid
        msg['References'] = ' '.join((x for x in (str(orig.get('References') or '').strip(), mid) if x))
    msg.set_content(reply_body(cfg, kind, name, role, company, _signature(cfg)))
    client.append_draft(client.drafts_mailbox(), msg.as_bytes())
    return msg['Message-ID']

def handle(conn: sqlite3.Connection, cfg: Config, client, found: List[Dict], *, actor: str='scheduler', smtp_factory=None, transport=None) -> Dict:
    out = {'alerts': 0, 'drafts': 0, 'problems': []}
    for f in found:
        r = conn.execute('SELECT r.*, j.company, j.role_title FROM replies r LEFT JOIN jobs j ON j.id = r.job_id WHERE r.id = ?', (f['reply_id'],)).fetchone()
        if r is None or r['kind'] not in cfg.alerts.kinds or r['alerted_at']:
            continue
        company, role = (r['company'] or 'a company', r['role_title'] or '')
        draft_id, note = (None, '')
        if cfg.alerts.reply_draft:
            try:
                draft_id = make_reply_draft(cfg, client, f['raw'], r['kind'], role, r['company'] or '')
                out['drafts'] += 1
            except Exception as exc:
                note = f'no reply draft ({exc})'[:120]
                out['problems'].append(note)
        word = KIND_WORD.get(r['kind'], r['kind'].title())
        title = f'{word}: {company}'
        body = (f'{role} · ' if role else '') + ('reply draft ready in Gmail → Drafts' if draft_id else 'open the reply in Gmail')
        click = cfg.server.public_url.rstrip('/') + '/#replies' if getattr(cfg.server, 'public_url', None) else ''
        how = notify(cfg, title, body, click, smtp_factory=smtp_factory, transport=transport)
        if how.startswith('failed'):
            out['problems'].append(how)
        else:
            out['alerts'] += 1
        with conn:
            conn.execute('UPDATE replies SET alerted_at = ?, alert_how = ?, reply_draft_msgid = ? WHERE id = ?', (utcnow(), how, draft_id, r['id']))
            audit.log(conn, actor, 'reply.alert', 'reply', r['id'], {'kind': r['kind'], 'how': how, 'draft': bool(draft_id), 'note': note})
    return out
