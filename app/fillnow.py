from __future__ import annotations
import re
import sqlite3
from typing import Dict
from urllib.parse import urlsplit
from .capture import NEVER_FETCH, CaptureError, new_capture, save_capture, site_of
from .config import Config

class FillError(Exception):
    pass

def _fallback_company(url: str, title: str) -> str:
    t = re.sub('\\s*[-|–·]\\s*(google forms?|greenhouse|lever|ashby|workday|careers?|jobs?)\\s*$', '', title or '', flags=re.I).strip()
    if t:
        parts = [p.strip() for p in re.split('\\s[|–-]\\s', t) if p.strip()]
        if len(parts) > 1:
            return parts[-1][:80]
    host = urlsplit(url).netloc.lower()
    host = re.sub('^(www|jobs|careers|apply|boards|job-boards)\\.', '', host)
    return host.split('.')[0].title() if host and 'google' not in host else 'Unknown company'
_FORM_HOSTS = re.compile('docs\\.google\\.com/forms|forms\\.gle|greenhouse\\.io|lever\\.co|ashbyhq\\.com|myworkdayjobs\\.com|workday|smartrecruiters\\.com|icims\\.com|taleo\\.net|successfactors|darwinbox|keka\\.com|zohorecruit|recruit\\.zoho|freshteam\\.com|recruitee\\.com|workable\\.com|bamboohr\\.com|jobvite\\.com|breezy\\.hr|typeform\\.com|jotform\\.com|forms\\.office\\.com|forms\\.microsoft\\.com|tally\\.so', re.I)

def looks_like_form(url: str) -> bool:
    u = (url or '').lower()
    if NEVER_FETCH.search(urlsplit(u).netloc):
        return False
    return bool(_FORM_HOSTS.search(u) or re.search('/(apply|application|job-application)(/|\\?|$)', u))

def fill_from_link(conn: sqlite3.Connection, cfg: Config, url: str, *, company: str='', role: str='', post: str='', fetch: bool=True, http_client=None) -> Dict:
    url = (url or '').strip()
    if not re.match('^https?://\\S+$', url):
        raise FillError("Paste the form's full link (starting with https://).")
    host = urlsplit(url).netloc.lower()
    if NEVER_FETCH.search(host):
        raise FillError('LinkedIn, Naukri and iimjobs are never opened by the assistant: apply there yourself (the LNI tab has your answers ready).')
    known = conn.execute('SELECT id, company, role_title FROM jobs WHERE apply_url = ? ORDER BY id DESC LIMIT 1', (url,)).fetchone()
    if known and conn.execute('SELECT 1 FROM applications WHERE job_id = ? AND form_url IS NOT NULL AND form_url != ?', (known['id'], url)).fetchone():
        known = None
    if known:
        return {'job_id': known['id'], 'company': known['company'], 'role': known['role_title'], 'new': False}
    try:
        cid = new_capture(conn, cfg, kind='paste', url=url, text=post or '', fetch=fetch and (not post), http_client=http_client)
    except CaptureError as exc:
        raise FillError(str(exc)) from exc
    import json
    row = conn.execute('SELECT title, extracted FROM captures WHERE id = ?', (cid,)).fetchone()
    e = json.loads(row['extracted'] or '{}')
    title = e.get('role_title') or row['title'] or ''
    co = (company or '').strip() or e.get('company') or _fallback_company(url, title)
    ro = (role or '').strip() or (title if title and title.lower() != co.lower() else '') or 'Application form'
    if co == 'Unknown company' and ro == 'Application form':
        m = re.search('/forms/d/(?:e/)?([\\w-]+)', url) or re.search('([\\w-]{6,})/?(?:\\?|$)', url)
        ro = f'Application form {(m.group(1) if m else url)[-8:]}'
    try:
        saved = save_capture(conn, cfg, cid, {'company': co, 'role_title': ro[:200], 'apply_url': url, 'jd_text': post or e.get('jd_text') or ''})
    except CaptureError as exc:
        raise FillError(str(exc)) from exc
    with conn:
        conn.execute("UPDATE jobs SET apply_url = ?, apply_method = CASE WHEN apply_method = 'unknown' THEN 'company_site' ELSE apply_method END WHERE id = ?", (url, saved['job_id']))
    return {'job_id': saved['job_id'], 'company': co, 'role': ro, 'new': not saved['merged']}

def recent(conn: sqlite3.Connection, limit: int=20):
    return [dict(r) for r in conn.execute("SELECT a.id AS application_id, a.state, a.hurdle_type, a.hurdle_action, a.note, a.sent_at, j.id AS job_id, j.company, j.role_title, j.apply_url, MAX(f.started_at) AS filled_at FROM form_runs f JOIN applications a ON a.id = f.application_id JOIN jobs j ON j.id = f.job_id WHERE f.trigger = 'paste' GROUP BY a.id ORDER BY filled_at DESC LIMIT ?", (limit,))]
