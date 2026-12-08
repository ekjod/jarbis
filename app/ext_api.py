from __future__ import annotations
import json
import re
import sqlite3
from typing import Dict, List, Optional, Tuple
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from . import audit
from .config import Config
from .db import connect, utcnow
HEADER = 'x-job-assistant'
NEVER = re.compile('lnkd\\.in', re.I)
PORTAL = re.compile('(^|\\.)(linkedin\\.com|naukri\\.com|iimjobs\\.com)$', re.I)

def url_key(url: str) -> str:
    u = url or ''
    m = re.search('linkedin\\.com.*?(?:currentJobId=|/jobs/view/(?:[^/?#]*-)?)(\\d{6,})', u)
    if m:
        return m.group(1)
    m = re.search('naukri\\.com.*?-(\\d{9,})(?:[/?#]|$)', u)
    if m:
        return m.group(1)
    m = re.search('iimjobs\\.com/j/[^?#]*?-(\\d{4,})\\.html', u)
    if m:
        return f'-{m.group(1)}.html'
    m = re.search('/forms/d/(?:e/)?([\\w-]{10,})', u)
    if m:
        return m.group(1)
    m = re.search('jobs\\.(?:eu\\.)?lever\\.co/([^/?#]+)/([0-9a-f-]{36})', u)
    if m:
        return f'{m.group(1)}/{m.group(2)}'
    m = re.search('greenhouse\\.io/.*?(?:jobs/|token=|gh_jid=)(\\d{5,})', u)
    if m:
        return m.group(1)
    return re.split('[?#]', u)[0].rstrip('/')

def find_application(conn: sqlite3.Connection, url: str) -> Optional[Dict]:
    key = url_key(url)
    if not key or len(key) < 8:
        return None
    like = f'%{key}%'
    row = conn.execute("SELECT a.* FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.form_url LIKE ? OR j.apply_url LIKE ? OR j.source_url LIKE ? ORDER BY a.state = 'submitted', a.id DESC LIMIT 1", (like, like, like)).fetchone()
    return dict(row) if row else None

def _portal_title(title: str) -> Tuple[str, str]:
    t = re.sub('^\\(\\d+\\)\\s*', '', title or '')
    t = re.sub('\\s*[|\\-–]\\s*(LinkedIn|Naukri\\.com|naukri\\.com|iimjobs\\.com|iimjobs)\\s*$', '', t, flags=re.I)
    parts = [x.strip() for x in re.split('\\s+\\|\\s+|\\s+-\\s+', t) if x.strip()]
    if len(parts) >= 2:
        return (parts[1][:120], parts[0][:150])
    return ('', (parts[0] if parts else '')[:150])

def portal_job(conn: sqlite3.Connection, url: str, title: str) -> Dict:
    from .capture import site_of
    key = url_key(url)
    row = conn.execute('SELECT * FROM jobs WHERE source_url LIKE ? OR apply_url LIKE ? ORDER BY id DESC LIMIT 1', (f'%{key}%', f'%{key}%')).fetchone() if key and len(key) >= 6 else None
    if row:
        return dict(row)
    site = site_of(url)
    company, role = _portal_title(title)
    company, role = (company or f'Unknown company ({site})', role or 'Application')
    clean = re.split('[?#]', url)[0] if site != 'linkedin' else f'https://www.linkedin.com/jobs/view/{key}/' if key.isdigit() else re.split('[?#]', url)[0]
    now = utcnow()
    dk = f'{re.sub('[^a-z0-9]+', ' ', company.lower()).strip()}|{re.sub('[^a-z0-9]+', ' ', role.lower()).strip()}|'
    if conn.execute('SELECT 1 FROM jobs WHERE dedupe_key = ?', (dk,)).fetchone():
        dk = f'{site}:{key or clean}'
    method = {'linkedin': 'linkedin_easy_apply', 'naukri': 'naukri'}.get(site, 'company_site')
    with conn:
        jid = conn.execute("INSERT INTO jobs (dedupe_key, platform, company, role_title, apply_method, source_url, apply_url, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)", (dk, site, company, role, method, clean, clean, now, now)).lastrowid
    return dict(conn.execute('SELECT * FROM jobs WHERE id = ?', (jid,)).fetchone())

def locate(conn: sqlite3.Connection, cfg: Config, url: str, title: str='') -> Tuple[Dict, Dict]:
    from .fillnow import fill_from_link
    from .forms.runner import FORM_METHOD, _application
    from .capture import site_of
    from urllib.parse import urlsplit
    if PORTAL.search(urlsplit(url).hostname or ''):
        job = portal_job(conn, url, title)
        site = site_of(url) or job.get('platform')
        return (job, _application(conn, job, site, re.split('#', url)[0]))
    app = find_application(conn, url)
    if app is None:
        key = url_key(url)
        job = conn.execute('SELECT * FROM jobs WHERE apply_url LIKE ? OR source_url LIKE ? ORDER BY id DESC LIMIT 1', (f'%{key}%', f'%{key}%')).fetchone() if key and len(key) >= 8 else None
        if job is None:
            got = fill_from_link(conn, cfg, re.split('#', url)[0], role=(title or '')[:150], fetch=False)
            job = conn.execute('SELECT * FROM jobs WHERE id = ?', (got['job_id'],)).fetchone()
        job = dict(job)
        site = site_of(url) or job.get('platform')
        app = _application(conn, job, FORM_METHOD.get(site) or 'ats', url)
    job = dict(conn.execute('SELECT * FROM jobs WHERE id = ?', (app['job_id'],)).fetchone())
    return (job, app)

def _fields(raw: List[Dict]):
    from .forms.answers import Field
    out = []
    for r in raw or []:
        try:
            f = Field(id=str(r['id']), label=str(r.get('label') or '')[:400], kind=str(r.get('kind') or 'text'), required=bool(r.get('required')), hint=str(r.get('hint') or '')[:400], options=[str(o.get('text') if isinstance(o, dict) else o) for o in r.get('options') or [] if (o.get('text') if isinstance(o, dict) else o)][:200], name=str(r.get('name') or '')[:200])
        except (KeyError, TypeError, AttributeError):
            continue
        if f.kind == 'combobox':
            f.searchable = not f.options
        out.append(f)
    return out

def answer_fields(conn: sqlite3.Connection, cfg: Config, job: Dict, raw: List[Dict], ai_on: Optional[bool]=None) -> Dict:
    from . import ai_assist as AIA
    from .forms.ai import answer_page
    from .forms.answers import Answerer, Context
    from .forms.runner import _cv_for
    ctx = Context(job=job, cv_path=_cv_for(conn, cfg, job), fill_drafts=True)
    answerer = Answerer(conn, cfg)
    fields = _fields(raw)
    plan = [(f, None if f.kind in ('grid', 'unsupported') else answerer.decide(f, ctx)) for f in fields]
    note = None
    if ai_on if ai_on is not None else AIA.is_on(conn, cfg, 'form_answers'):
        open_fields = [f for f, d in plan if d is not None and d.action == 'unknown' and f.label and (f.kind not in ('file', 'gfile'))]
        if open_fields:
            decided = [(f, d) for f, d in plan if d is not None and d.action == 'fill']
            got, note = answer_page(conn, cfg, ctx, open_fields, decided)
            plan = [(f, got.get(f.id, d) if d is not None and d.action == 'unknown' else d) for f, d in plan]
    answers, left, record = ([], [], [])
    for f, d in plan:
        if f.kind == 'gfile':
            if f.required or re.search('resume|\\bcv\\b|curriculum', f.label, re.I):
                left.append(f'Upload your CV in "{f.label}" (Google Forms uploads go through Google Drive)')
            continue
        if d is None:
            if f.required:
                left.append(f.label or 'a question')
            record.append({'label': f.label, 'kind': f.kind, 'status': 'left', 'required': f.required})
            continue
        if d.action == 'fill':
            v = d.value
            if f.kind == 'file':
                v = '@cv' if ctx.cv_path else None
            elif isinstance(v, dict):
                v = {k: str(x) for k, x in v.items() if x is not None}
            elif isinstance(v, (list, tuple)):
                v = [str(x) for x in v]
            elif v is not None:
                v = str(v)
            if v in (None, '', []):
                if f.required:
                    left.append(f.label)
                continue
            answers.append({'id': f.id, 'kind': f.kind, 'value': v})
            record.append({'label': f.label, 'kind': f.kind, 'status': 'filled', 'source': d.source, 'value': v if isinstance(v, str) else json.dumps(v)})
        elif d.action == 'unknown':
            if d.draft:
                answers.append({'id': f.id, 'kind': f.kind, 'value': d.draft})
                record.append({'label': f.label, 'kind': f.kind, 'status': 'filled', 'source': 'claude draft', 'value': d.draft})
            else:
                if f.label and f.kind not in ('check',):
                    left.append(f.label)
                record.append({'label': f.label, 'kind': f.kind, 'status': 'unknown', 'required': f.required, 'options': f.options[:12], 'note': d.note})
        elif d.action in ('hurdle', 'leave') and d.note:
            left.append(d.note)
            record.append({'label': f.label, 'kind': f.kind, 'status': d.action, 'note': d.note})
        else:
            record.append({'label': f.label, 'kind': f.kind, 'status': d.action, 'note': d.note})
    return {'answers': answers, 'left': left[:15], 'record': record, 'ai_note': note, 'cv_name': cfg.cv_file_name if ctx.cv_path else None}

def add_routes(app: FastAPI, cfg: Config) -> None:

    def _check(request: Request):
        if request.headers.get(HEADER) != '1':
            raise HTTPException(403, 'The Jarbis extension only.')

    def _conn():
        return connect(cfg.db_path)

    @app.get('/api/ext/ping')
    def ext_ping(request: Request):
        _check(request)
        return {'ok': True, 'name': 'Jarbis'}

    @app.post('/api/ext/capture')
    async def ext_capture(request: Request):
        _check(request)
        from .capture import CaptureError, ext_preview, new_capture
        body = await request.json()
        text = str(body.get('text') or '').strip()
        url = str(body.get('url') or '')
        if len(text) < 40:
            return JSONResponse({'error': "Select the post's text first (at least a couple of lines)."}, status_code=400)
        if url and (not url.startswith(('http://', 'https://'))):
            url = ''
        conn = _conn()
        try:
            cid = new_capture(conn, cfg, kind='extension', url=url, title=str(body.get('title') or '')[:300], text=text[:50000], fetch=False)
            return ext_preview(conn, cfg, cid)
        except CaptureError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        finally:
            conn.close()

    @app.post('/api/ext/capture/{cid}/save')
    async def ext_capture_save(request: Request, cid: int):
        _check(request)
        from .capture import CaptureError, ext_save
        body = await request.json()
        fields = {k: str(body.get(k) or '') for k in ('company', 'role_title', 'location', 'apply_email', 'posted', 'experience_text', 'salary_text', 'work_mode')}
        conn = _conn()
        try:
            return ext_save(conn, cfg, cid, fields, client_factory=getattr(app.state, 'gmail_factory', None))
        except CaptureError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        finally:
            conn.close()

    @app.post('/api/ext/scan')
    async def ext_scan(request: Request):
        _check(request)
        from . import postscan
        body = await request.json()
        posts = body.get('posts')
        if not isinstance(posts, list):
            return JSONResponse({'error': 'No posts were read from the page.'}, status_code=400)
        page = {'url': str(body.get('url') or '')[:500], 'total': body.get('total') or len(posts), 'posts': posts}
        return postscan.start(cfg, page, client_factory=getattr(app.state, 'gmail_factory', None))

    @app.get('/api/ext/scan/{sid}')
    def ext_scan_status(request: Request, sid: int):
        _check(request)
        from . import postscan
        got = postscan.status(sid)
        if got is None:
            return JSONResponse({'error': "That scan isn't known (Jarbis restarted?). Its results are on the LNI tab."}, status_code=404)
        return got

    @app.post('/api/ext/answers')
    async def ext_answers(request: Request):
        _check(request)
        body = await request.json()
        url = str(body.get('url') or '')
        if not url.startswith(('http://', 'https://')) or NEVER.search(url):
            return JSONResponse({'error': "The assistant doesn't fill this site."}, status_code=400)
        conn = _conn()
        try:
            job, appl = locate(conn, cfg, url, str(body.get('title') or ''))
            if appl['state'] == 'submitted':
                return {'app_id': appl['id'], 'answers': [], 'left': [], 'already': "You've already applied for this one (recorded as submitted)."}
            got = answer_fields(conn, cfg, job, body.get('fields') or [])
            now = utcnow()
            left = '; '.join((x[:80] for x in got['left'][:6]))
            note = 'Filled in your own Chrome by the Jarbis extension' + (f'; left for you: {left}' if left else '') + '. Check it and press Submit there; the confirmation is recorded by itself.'
            with conn:
                run_id = conn.execute("INSERT INTO form_runs (application_id, job_id, trigger, started_at, finished_at, url, outcome, pages, fields) VALUES (?, ?, 'extension', ?, ?, ?, 'filled', 1, ?)", (appl['id'], job['id'], now, now, url, json.dumps(got['record'], ensure_ascii=False))).lastrowid
                conn.execute("UPDATE applications SET state = 'draft', hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, hurdle_link = NULL, hurdle_at = NULL, form_url = ?, note = ?, updated_at = ? WHERE id = ? AND state != 'submitted'", (url, note[:600], now, appl['id']))
                audit.log(conn, 'me', 'form.filled_in_your_chrome', 'application', appl['id'], {'run_id': run_id, 'url': url, 'filled': len(got['answers']), 'left': got['left'][:10], 'read': len(body.get('fields') or []), 'ai_note': got['ai_note']})
            return {'app_id': appl['id'], 'run_id': run_id, 'company': job.get('company'), 'role': job.get('role_title'), 'answers': got['answers'], 'left': got['left'], 'cv_name': got['cv_name'], 'ai_note': got['ai_note']}
        finally:
            conn.close()

    @app.get('/api/ext/cv/{app_id}')
    def ext_cv(app_id: int, request: Request):
        _check(request)
        from .forms.runner import _cv_for
        conn = _conn()
        try:
            row = conn.execute('SELECT j.* FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.id = ?', (app_id,)).fetchone()
            path = _cv_for(conn, cfg, dict(row)) if row else None
        finally:
            conn.close()
        if not path:
            raise HTTPException(404, 'No CV')
        return FileResponse(path, media_type='application/pdf', filename=cfg.cv_file_name)

    @app.post('/api/ext/confirmed')
    async def ext_confirmed(request: Request):
        _check(request)
        from .forms.page import CONFIRMED
        from .forms.runner import record_by_you
        body = await request.json()
        url, text = (str(body.get('url') or ''), str(body.get('text') or ''))
        m = CONFIRMED.search(text)
        if not m:
            return {'recorded': False}
        conn = _conn()
        try:
            appl = find_application(conn, url)
            if appl is None or appl['state'] == 'submitted':
                return {'recorded': False}
            run = conn.execute('SELECT id FROM form_runs WHERE application_id = ? ORDER BY id DESC LIMIT 1', (appl['id'],)).fetchone()
            record_by_you(conn, appl['id'], appl['job_id'], run['id'] if run else None, {'url': url, 'text': text[max(0, m.start() - 200):m.end() + 400].strip()})
            return {'recorded': True, 'app_id': appl['id']}
        finally:
            conn.close()

    @app.post('/api/ext/error')
    async def ext_error(request: Request):
        _check(request)
        from .forms.runner import record_submit_error
        body = await request.json()
        errors = [str(e)[:240] for e in body.get('errors') or []][:6]
        conn = _conn()
        try:
            appl = find_application(conn, str(body.get('url') or ''))
            if appl is None or not errors:
                return {'recorded': False}
            record_submit_error(conn, appl['id'], errors, str(body.get('url') or ''), None)
            return {'recorded': True}
        finally:
            conn.close()
