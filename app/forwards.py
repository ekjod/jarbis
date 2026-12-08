from __future__ import annotations
import json
import re
import sqlite3
from email import message_from_bytes, policy
from typing import Callable, Dict, List, Optional, Tuple
from bs4 import BeautifulSoup
from . import audit
from .config import Config
from .mail.message import parse_email
_FWD_START = re.compile('^-{2,}\\s*(forwarded message|original message)\\s*-{2,}\\s*$', re.I)
_HEADER = re.compile('^\\s*(from|sent|date|subject|to|cc|bcc|reply-to)\\s*:\\s', re.I)
_WROTE = re.compile('^on .{6,120} wrote:\\s*$', re.I)
_URL = re.compile('https?://[^\\s<>\\"\')\\]]+')

def forward_query(cfg: Config, days: int) -> str:
    own = sorted({a.address.lower() for a in cfg.gmail.accounts} | {cfg.addresses.send_from.lower()})
    tag = cfg.gmail.forward_tag
    label = re.sub('[/\\s]+', '-', tag.lower())
    processed = re.sub('[/\\s]+', '-', cfg.gmail.processed_label.lower())
    who = ' OR '.join(own)
    return f'(label:{label} OR subject:{tag}) from:({who}) to:({who}) newer_than:{days}d -label:{processed}'

def post_text(body: str, tag: str) -> str:
    out: List[str] = []
    in_headers = False
    for line in (body or '').splitlines():
        line = re.sub('^\\s*(>\\s?)+', '', line)
        s = line.strip()
        if _FWD_START.match(s):
            in_headers = True
            continue
        if in_headers:
            if not s:
                in_headers = False
            elif _HEADER.match(s):
                continue
            else:
                in_headers = False
        if _HEADER.match(s) and len(out) < 2:
            continue
        if _WROTE.match(s):
            continue
        if s.lower() == tag.lower():
            continue
        out.append(line)
    return '\n'.join(out).strip()

def _parts(raw: bytes) -> Tuple[str, str, List[Tuple[str, bytes]]]:
    msg = message_from_bytes(raw, policy=policy.default)
    text = html = ''
    images: List[Tuple[str, bytes]] = []
    for part in msg.walk():
        if part.get_content_maintype() == 'multipart':
            continue
        ctype = part.get_content_type()
        if part.get_content_maintype() == 'image':
            data = part.get_payload(decode=True) or b''
            if len(data) > 2000:
                images.append((ctype, data))
            continue
        if part.get_content_disposition() == 'attachment':
            continue
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            content = (part.get_payload(decode=True) or b'').decode('utf-8', errors='replace')
        if ctype == 'text/plain' and (not text):
            text = content
        elif ctype == 'text/html' and (not html):
            html = BeautifulSoup(content, 'html.parser').get_text('\n')
    return (text, html, images)

def looks_like_company(name: str) -> bool:
    n = (name or '').strip()
    return 2 <= len(n) <= 60 and len(n.split()) <= 7 and (not re.search('[.!?]\\s|,\\s.*,|\\b(looks|saw|apply|link)\\b', n, re.I))

def looks_like_role(title: str, preview: Dict) -> bool:
    t = (title or '').strip()
    return 3 <= len(t) <= 90 and len(t.split()) <= 12 and (not re.search('[!?]|\\b(apply|link|soon)\\b', t, re.I))

def _already(conn: sqlite3.Connection, msgid: str) -> bool:
    return conn.execute("SELECT 1 FROM captures WHERE kind = 'gmail_forward' AND note LIKE ?", (f'%gmail:{msgid}%',)).fetchone() is not None

def handle(conn: sqlite3.Connection, cfg: Config, raw: bytes, msgid: str, *, account: str, actor: str='scheduler', ocr: Optional[Callable]=None, client_factory=None) -> Dict:
    from .capture import CaptureError, emails_in, ext_preview, ext_save, new_capture
    from .ocr import read_image
    ocr = ocr or (lambda data, ctype: read_image(cfg, data, ctype))
    if _already(conn, msgid):
        return {'status': 'already'}
    email = parse_email(raw, gmail_msgid=msgid)
    own_addrs = {a.address.lower() for a in cfg.gmail.accounts} | {cfg.addresses.send_from.lower()}
    if email.sender.lower() not in own_addrs:
        return {'status': 'not_yours', 'note': f'from {email.sender}: only posts you send yourself are read'}
    text, html, images = _parts(raw)
    tag = cfg.gmail.forward_tag
    body = post_text(text or html, tag)
    shot_texts, problems = ([], [])
    for ctype, data in images[:4]:
        got, problem = ocr(data, ctype)
        if got:
            shot_texts.append(got)
        if problem:
            problems.append(problem)
    blob = body
    if shot_texts:
        blob = (blob + '\n\n' if blob else '') + '\n\n'.join(shot_texts)
    subject = re.sub('\\b' + re.escape(tag) + '\\b[:\\s-]*', '', email.subject or '', flags=re.I)
    subject = re.sub('^\\s*(fwd?|fw)\\s*:\\s*', '', subject.strip(), flags=re.I).strip()
    own = {a.address.lower() for a in cfg.gmail.accounts} | {cfg.addresses.send_from.lower()}
    out: Dict = {'status': '', 'subject': email.subject, 'screenshots': len(images), 'read': len(shot_texts), 'problems': problems}
    if len(blob) < 40:
        out['status'] = 'empty'
        out['note'] = 'no post text found' + (f' ({'; '.join(problems)})' if problems else '')
        return out
    url = next((u for u in _URL.findall(blob) if 'linkedin.com' in u or 'lnkd.in' in u), '')
    note = f'forwarded to Gmail ({account}) · gmail:{msgid}' + (f' · {len(shot_texts)} screenshot(s) read' if shot_texts else '')
    try:
        cid = new_capture(conn, cfg, kind='gmail_forward', url=url, title=subject[:300], text=blob, fetch=False)
    except CaptureError as exc:
        return {**out, 'status': 'error', 'note': str(exc)}
    with conn:
        conn.execute('UPDATE captures SET note = ? WHERE id = ?', (note, cid))
    pv = ext_preview(conn, cfg, cid)
    f = dict(pv['fields'])
    found = [a for a in pv['emails_found'] if a not in own]
    f['apply_email'] = found[0] if found else ''
    out.update(capture_id=cid, company=f['company'], role=f['role_title'], address=f['apply_email'])
    if not (looks_like_company(f['company']) and looks_like_role(f['role_title'], pv)):
        out['status'] = 'needs_you'
        return out
    try:
        r = ext_save(conn, cfg, cid, f, client_factory=client_factory)
    except CaptureError as exc:
        return {**out, 'status': 'needs_you', 'note': str(exc)}
    if r.get('duplicate'):
        out['status'] = 'duplicate'
        return out
    out.update(status='saved', job_id=r['job_id'], drafted=bool(r.get('draft') and r['draft'].get('state') == 'draft'), draft_error=r.get('draft_error'))
    notes = []
    if f['apply_email'] and f['apply_email'] not in emails_in(body):
        notes.append('the address was read from a screenshot: check every character before sending')
    if len(found) > 1:
        notes.append(f"the post gives {len(found)} addresses; {found[0]} was used: check it's the right one")
    if notes and r.get('draft'):
        row = conn.execute('SELECT id, warnings FROM applications WHERE id = ?', (r['draft']['id'],)).fetchone()
        if row:
            with conn:
                conn.execute('UPDATE applications SET warnings = ? WHERE id = ?', (json.dumps(json.loads(row['warnings'] or '[]') + notes), row['id']))
    out['notes'] = notes
    return out

def scan_forwards(conn: sqlite3.Connection, cfg: Config, client, *, account: str, days: int, actor: str='scheduler', dry_run: bool=False, ocr: Optional[Callable]=None, client_factory=None) -> Dict:
    summary: Dict = {'emails': 0, 'saved': 0, 'drafted': 0, 'duplicate': 0, 'needs_you': 0, 'empty': 0, 'items': []}
    uids = client.search(forward_query(cfg, days))[-50:]
    summary['emails'] = len(uids)
    done: List[str] = []
    for uid, msgid, raw in client.fetch(uids):
        if dry_run:
            continue
        r = handle(conn, cfg, raw, msgid, account=account, actor=actor, ocr=ocr, client_factory=client_factory)
        st = r['status']
        if st in summary:
            summary[st] += 1
        summary['drafted'] += 1 if r.get('drafted') else 0
        summary['items'].append({k: r.get(k) for k in ('status', 'company', 'role', 'address', 'note', 'notes')})
        if st not in ('error', 'not_yours'):
            done.append(uid)
    if done and (not dry_run):
        client.ensure_label(cfg.gmail.processed_label)
        client.add_label(done, cfg.gmail.processed_label)
        with conn:
            audit.log(conn, actor, 'gmail.forwards', details={'account': account, **{k: v for k, v in summary.items() if k != 'items'}, 'items': summary['items'][:20]})
    return summary
