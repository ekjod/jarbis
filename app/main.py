from __future__ import annotations
import datetime as dt
import json
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from . import __version__, audit, byhand, nav
from .config import Config, load_config
from .cvs import CVError, cv_file_path, store_cv
from .db import JOB_TAB, connect, migrate, table_counts, utcnow
from .mail.imap_client import has_credentials
from .replies import KIND_LABEL as REPLY_KINDS
from .profile_seed import AlreadySeeded, extract_numbers, profile_is_seeded, seed_profile
APP_DIR = Path(__file__).resolve().parent
EDITABLE = {'profile_items': {'item_key', 'value', 'verified'}, 'facts': {'text', 'note', 'verified', 'on_cv', 'is_simulation'}, 'answers': {'question', 'answer', 'rule', 'verified'}}
ENTITY = {'profile_items': 'profile_item', 'facts': 'fact', 'answers': 'answer'}
PARTIAL = {'profile_items': '_item.html', 'facts': '_fact.html', 'answers': '_answer.html'}
VAR = {'profile_items': 'it', 'facts': 'f', 'answers': 'a'}
URL = {'profile_items': '/profile', 'facts': '/facts', 'answers': '/answers'}
from .ownchrome import open_in_chrome

def create_app(config_path=None, cfg: Optional[Config]=None) -> FastAPI:
    cfg = cfg or load_config(config_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        conn = connect(cfg.db_path)
        try:
            applied = migrate(conn)
            if applied:
                audit.log(conn, 'system', 'db.migrate', details={'applied': applied})
                conn.commit()
            try:
                from .cvs import register_existing
                register_existing(conn, cfg)
            except Exception:
                pass
        finally:
            conn.close()
        from .scheduler import Scheduler
        sched = Scheduler(cfg) if Scheduler.wanted(cfg) else None
        if sched:
            sched.forms = getattr(_app.state, 'forms', None)
            sched.start()
        _app.state.scheduler = sched
        try:
            yield
        finally:
            if sched:
                sched.stop()
    app = FastAPI(title='Jarbis', version=__version__, lifespan=lifespan)
    app.state.cfg = cfg
    from .forms.worker import FormWorker
    app.state.forms = FormWorker(cfg)
    app.state.careers_progress = {}
    app.mount('/static', StaticFiles(directory=str(APP_DIR / 'static')), name='static')
    templates = Jinja2Templates(directory=str(APP_DIR / 'templates'))
    tz = ZoneInfo(cfg.timezone)

    def localtime(value: Optional[str]) -> str:
        if not value:
            return ''
        try:
            return dt.datetime.fromisoformat(value).astimezone(tz).strftime('%d %b %Y, %H:%M')
        except ValueError:
            return value

    def fromjson(value):
        if not value:
            return []
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    templates.env.filters['localtime'] = localtime
    templates.env.filters['fromjson'] = fromjson
    templates.env.filters['pretty'] = lambda v: json.dumps(fromjson(v), ensure_ascii=False, indent=1)

    def agewindow(job) -> str:
        from .discovery import age_window
        return age_window(job['posted_after'], job['posted_before'])
    templates.env.filters['agewindow'] = agewindow
    templates.env.globals.update(cfg=cfg, version=__version__, nav_tabs=nav.TABS, nav_where=nav.where)

    def get_conn():
        conn = connect(cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def _llm_ready() -> bool:
        try:
            from .ai_assist import usable
            from .db import connect as _c
            c = _c(cfg.db_path)
            try:
                return usable(c, cfg, 'form_answers')
            finally:
                c.close()
        except Exception:
            return False

    def render(request: Request, name: str, status_code: int=200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def is_htmx(request: Request) -> bool:
        return request.headers.get('HX-Request') == 'true'

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def get_row(conn: sqlite3.Connection, table: str, row_id: int) -> sqlite3.Row:
        row = conn.execute(f'SELECT * FROM {table} WHERE id = ?', (row_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f'{ENTITY[table]} {row_id} not found')
        return row

    def update_row(conn: sqlite3.Connection, table: str, row_id: int, changes: dict) -> sqlite3.Row:
        allowed = EDITABLE[table]
        changes = {k: v for k, v in changes.items() if k in allowed}
        old = get_row(conn, table, row_id)
        diff = {k: {'from': old[k], 'to': v} for k, v in changes.items() if old[k] != v}
        if diff:
            sets = {k: changes[k] for k in diff}
            if any((k != 'verified' for k in diff)):
                sets['source'] = 'me'
            if table == 'facts' and 'text' in diff:
                sets['numbers'] = json.dumps(extract_numbers(sets['text']), ensure_ascii=False)
            sets['updated_at'] = utcnow()
            cols = ', '.join((f'{k} = ?' for k in sets))
            with conn:
                conn.execute(f'UPDATE {table} SET {cols} WHERE id = ?', (*sets.values(), row_id))
                audit.log(conn, 'me', f'{ENTITY[table]}.update', ENTITY[table], row_id, {'changes': diff, 'previous_source': old['source']})
        return get_row(conn, table, row_id)

    def row_response(request: Request, table: str, row: sqlite3.Row):
        if is_htmx(request):
            return render(request, PARTIAL[table], **{VAR[table]: row})
        return redirect(f'{URL[table]}#{ENTITY[table]}-{row['id']}')

    def toggle_verified(request: Request, conn: sqlite3.Connection, table: str, row_id: int):
        row = get_row(conn, table, row_id)
        row = update_row(conn, table, row_id, {'verified': 0 if row['verified'] else 1})
        return row_response(request, table, row)

    def delete_row(request: Request, conn: sqlite3.Connection, table: str, row_id: int):
        old = get_row(conn, table, row_id)
        with conn:
            conn.execute(f'DELETE FROM {table} WHERE id = ?', (row_id,))
            audit.log(conn, 'me', f'{ENTITY[table]}.delete', ENTITY[table], row_id, {'deleted': dict(old)})
        if is_htmx(request):
            return HTMLResponse('')
        return redirect(URL[table])

    def checkbox(v: Optional[str]) -> int:
        return 1 if v else 0
    manual_sites = set(cfg.manual_list.platforms)
    FORM_METHODS = ('google_form', 'greenhouse', 'lever', 'workday', 'other_ats', 'ats', 'company_site')
    APP_KINDS = {'email': 'Email', 'google_form': 'Google Forms', 'lni': 'LNI (by hand)', 'career': 'Career sites', 'all': 'All'}

    def _fam_labels() -> dict:
        from .scoring import RulesError, load_rules
        try:
            return {n: f['label'] for n, f, _ in load_rules(cfg).families}
        except RulesError:
            return {}
    from . import onboard_web
    onboard_web.register(app, cfg, render, redirect, get_conn, lambda: connect(cfg.db_path))

    @app.get('/healthz')
    def healthz():
        return JSONResponse({'ok': True, 'version': __version__, 'mode': cfg.mode, 'test_mode': cfg.test_mode.enabled})

    @app.get('/', response_class=HTMLResponse)
    def today(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        if not cfg.profile_md.is_file():
            return redirect('/setup')
        unverified = {t: conn.execute(f'SELECT COUNT(*) FROM {t} WHERE verified = 0').fetchone()[0] for t in ('profile_items', 'facts', 'answers')}
        from . import updater as _upd
        return render(request, 'today.html', upd=_upd.status(conn, cfg), counts=table_counts(conn), unverified=unverified, seeded=profile_is_seeded(conn), open_items=conn.execute("SELECT * FROM profile_items WHERE section = 'Open Items' ORDER BY position").fetchall(), cvs=conn.execute('SELECT * FROM cv_versions ORDER BY id').fetchall(), recent=audit.recent(conn, 8), sched=_schedule_info(request, conn), app_counts=_application_counts(conn), replies=[dict(r) for r in conn.execute('SELECT r.*, j.company, j.role_title FROM replies r LEFT JOIN jobs j ON j.id = r.job_id ORDER BY r.received_at DESC LIMIT 6')], unseen=conn.execute('SELECT COUNT(*) FROM replies WHERE seen = 0').fetchone()[0], kind_label=REPLY_KINDS, last_summary=conn.execute("SELECT * FROM summaries WHERE status != 'preview' ORDER BY id DESC LIMIT 1").fetchone(), summary_at=cfg.schedule.summary_time, followups_waiting=conn.execute("SELECT COUNT(*) FROM applications WHERE followup_state = 'draft'").fetchone()[0], hand=byhand.progress(conn, cfg), hurdle_count=conn.execute("SELECT COUNT(*) FROM applications WHERE state IN ('blocked', 'uncertain')").fetchone()[0], question_groups=_question_groups(conn))

    def _question_groups(conn: sqlite3.Connection) -> int:
        from .forms.questions import open_groups
        return len(open_groups(conn))

    def _application_counts(conn: sqlite3.Connection) -> dict:
        out = {'email_sent': 0, 'email_drafts': 0, 'by_hand': 0, 'blocked': 0}
        for method, state, n in conn.execute('SELECT method, state, COUNT(*) FROM applications GROUP BY 1, 2'):
            if state == 'blocked':
                out['blocked'] += n
            elif method == 'email' and state == 'submitted':
                out['email_sent'] += n
            elif method == 'email' and state == 'draft':
                out['email_drafts'] += n
            elif state == 'submitted':
                out['by_hand'] += n
            elif state == 'draft':
                out['forms_filled'] = out.get('forms_filled', 0) + n
        return out

    def _schedule_info(request: Request, conn: sqlite3.Connection) -> dict:
        from .scheduler import last_run, next_retry, next_slot
        running = getattr(request.app.state, 'scheduler', None) is not None
        last = last_run(conn)
        now = dt.datetime.now(dt.timezone.utc)
        nxt = next_slot(now, cfg)
        retry = next_retry(now, conn, cfg) if running else None
        return {'running': running, 'last': last, 'next': nxt.strftime('%a %H:%M'), 'retry': retry.astimezone(tz).strftime('%H:%M') if retry else None, 'every': cfg.schedule.gmail_scan_every_hours, 'hours': cfg.schedule.active_hours}

    @app.post('/run-now')
    def run_now():
        from .scheduler import run_cycle
        r = run_cycle(cfg, trigger='manual')
        return redirect('/?msg=' + quote(f'Run {r['status']}: {r['summary']}'))

    @app.post('/setup/seed')
    def setup_seed(replace: Optional[str]=Form(None), conn: sqlite3.Connection=Depends(get_conn)):
        md = cfg.profile_md.read_text(encoding='utf-8')
        try:
            seed_profile(conn, md, replace=bool(replace), actor='me')
        except AlreadySeeded:
            return redirect('/settings?error=' + quote("Already imported. Tick 'replace' to re-import."))
        return redirect('/profile')

    @app.get('/profile', response_class=HTMLResponse)
    def profile(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        sections: 'OrderedDict[str, OrderedDict[str, list]]' = OrderedDict()
        for row in conn.execute('SELECT * FROM profile_items ORDER BY position, id'):
            sections.setdefault(row['section'], OrderedDict()).setdefault(row['subsection'], []).append(row)
        return render(request, 'profile.html', sections=sections)

    @app.post('/profile/items', response_class=HTMLResponse)
    def add_item(section: str=Form(...), subsection: str=Form(''), item_key: str=Form(''), value: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        section, value = (section.strip(), value.strip())
        if not section or not value:
            raise HTTPException(status_code=400, detail='section and value are required')
        last = conn.execute('SELECT MAX(position) FROM profile_items WHERE section = ? AND subsection = ?', (section, subsection)).fetchone()[0]
        if last is None:
            last = conn.execute('SELECT COALESCE(MAX(position), 0) FROM profile_items').fetchone()[0]
        now = utcnow()
        with conn:
            conn.execute('UPDATE profile_items SET position = position + 1 WHERE position > ?', (last,))
            cur = conn.execute("INSERT INTO profile_items (section, subsection, item_key, value, depth, position, verified, source, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, 1, 'me', ?, ?)", (section, subsection, item_key.strip() or None, value, last + 1, now, now))
            audit.log(conn, 'me', 'profile_item.create', 'profile_item', cur.lastrowid, {'section': section, 'subsection': subsection, 'item_key': item_key, 'value': value})
        return redirect(f'/profile#profile_item-{cur.lastrowid}')

    @app.post('/profile/items/{item_id}')
    def edit_item(item_id: int, request: Request, item_key: str=Form(''), value: str=Form(''), verified: Optional[str]=Form(None), conn: sqlite3.Connection=Depends(get_conn)):
        row = update_row(conn, 'profile_items', item_id, {'item_key': item_key.strip() or None, 'value': value.strip(), 'verified': checkbox(verified)})
        return row_response(request, 'profile_items', row)

    @app.post('/profile/items/{item_id}/verify')
    def verify_item(item_id: int, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        return toggle_verified(request, conn, 'profile_items', item_id)

    @app.post('/profile/items/{item_id}/delete')
    def delete_item(item_id: int, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        return delete_row(request, conn, 'profile_items', item_id)

    @app.get('/facts', response_class=HTMLResponse)
    def facts(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        groups: 'OrderedDict[str, OrderedDict[str, list]]' = OrderedDict()
        for row in conn.execute('SELECT * FROM facts ORDER BY position, id'):
            cat = 'Experience' if row['category'] == 'experience' else 'Projects'
            groups.setdefault(cat, OrderedDict()).setdefault(row['entity'], []).append(row)
        return render(request, 'facts.html', groups=groups)

    @app.post('/facts/{fact_id}')
    def edit_fact(fact_id: int, request: Request, text: str=Form(''), note: str=Form(''), verified: Optional[str]=Form(None), on_cv: Optional[str]=Form(None), is_simulation: Optional[str]=Form(None), conn: sqlite3.Connection=Depends(get_conn)):
        if not text.strip():
            raise HTTPException(status_code=400, detail='text is required')
        row = update_row(conn, 'facts', fact_id, {'text': text.strip(), 'note': note.strip() or None, 'verified': checkbox(verified), 'on_cv': checkbox(on_cv), 'is_simulation': checkbox(is_simulation)})
        return row_response(request, 'facts', row)

    @app.post('/facts/{fact_id}/verify')
    def verify_fact(fact_id: int, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        return toggle_verified(request, conn, 'facts', fact_id)

    @app.get('/answers', response_class=HTMLResponse)
    def answers(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        rows = conn.execute('SELECT * FROM answers ORDER BY kind DESC, position, id').fetchall()
        return render(request, 'answers.html', standard=[r for r in rows if r['kind'] == 'standard'], bank=[r for r in rows if r['kind'] == 'bank'])

    @app.post('/answers')
    def add_answer(question: str=Form(''), answer: str=Form(''), rule: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        if not question.strip() or not answer.strip():
            raise HTTPException(status_code=400, detail='question and answer are required')
        pos = conn.execute('SELECT COALESCE(MAX(position), 0) + 1 FROM answers').fetchone()[0]
        now = utcnow()
        with conn:
            cur = conn.execute("INSERT INTO answers (kind, question, answer, rule, tags, position, verified, source, created_at, updated_at) VALUES ('bank', ?, ?, ?, '[]', ?, 1, 'me', ?, ?)", (question.strip(), answer.strip(), rule.strip() or None, pos, now, now))
            audit.log(conn, 'me', 'answer.create', 'answer', cur.lastrowid, {'question': question.strip(), 'answer': answer.strip()})
        return redirect(f'/answers#answer-{cur.lastrowid}')

    @app.post('/answers/{answer_id}')
    def edit_answer(answer_id: int, request: Request, question: str=Form(''), answer: str=Form(''), rule: str=Form(''), verified: Optional[str]=Form(None), conn: sqlite3.Connection=Depends(get_conn)):
        if not question.strip() or not answer.strip():
            raise HTTPException(status_code=400, detail='question and answer are required')
        row = update_row(conn, 'answers', answer_id, {'question': question.strip(), 'answer': answer.strip(), 'rule': rule.strip() or None, 'verified': checkbox(verified)})
        return row_response(request, 'answers', row)

    @app.post('/answers/{answer_id}/verify')
    def verify_answer(answer_id: int, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        return toggle_verified(request, conn, 'answers', answer_id)

    @app.post('/answers/{answer_id}/delete')
    def delete_answer(answer_id: int, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        return delete_row(request, conn, 'answers', answer_id)

    @app.get('/cvs', response_class=HTMLResponse)
    def cvs(request: Request, error: str='', ok: str='', conn: sqlite3.Connection=Depends(get_conn)):
        rows = conn.execute('SELECT * FROM cv_versions ORDER BY id').fetchall()
        return render(request, 'cvs.html', cvs=rows, error=error, ok=ok)

    @app.post('/cvs/{label}/upload')
    async def upload_cv(label: str, file: UploadFile=File(...), conn: sqlite3.Connection=Depends(get_conn)):
        data = await file.read()
        try:
            res = store_cv(conn, cfg, label, data, file.filename or 'cv.pdf', actor='me')
        except CVError as exc:
            return redirect(f'/cvs?error={quote(str(exc))}#cv-{label}')
        return redirect(f'/cvs?ok={quote('Saved as ' + res['stored_as'])}#cv-{label}')

    @app.post('/cvs/{label}/rules')
    def cv_rules(label: str, role_families: str=Form(''), notes: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        row = conn.execute('SELECT * FROM cv_versions WHERE label = ?', (label,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='unknown CV version')
        fams = [f.strip() for f in role_families.split(';') if f.strip()]
        new = json.dumps(fams, ensure_ascii=False)
        with conn:
            conn.execute("UPDATE cv_versions SET role_families = ?, notes = ?, source = 'me', updated_at = ? WHERE id = ?", (new, notes.strip() or None, utcnow(), row['id']))
            audit.log(conn, 'me', 'cv_version.update', 'cv_version', row['id'], {'role_families': {'from': fromjson(row['role_families']), 'to': fams}, 'notes': {'from': row['notes'], 'to': notes.strip() or None}})
        return redirect(f'/cvs#cv-{label}')

    @app.get('/cvs/{label}/file')
    def cv_file(label: str, conn: sqlite3.Connection=Depends(get_conn)):
        row = conn.execute('SELECT * FROM cv_versions WHERE label = ?', (label,)).fetchone()
        if row is None or not row['file_path']:
            raise HTTPException(status_code=404, detail='no file uploaded for this CV version')
        path = cv_file_path(cfg, row)
        if not path.is_file():
            raise HTTPException(status_code=404, detail='file missing on disk')
        return FileResponse(str(path), media_type='application/pdf', filename=cfg.cv_file_name, content_disposition_type='inline')

    @app.get('/jobs', response_class=HTMLResponse)
    def jobs(request: Request, site: str='', q: str='', msg: str='', error: str='', decision: str='apply', family: str='', sort: str='score', conn: sqlite3.Connection=Depends(get_conn)):
        import json as _json
        where, args = (' WHERE 1=1', [])
        if site:
            where += ' AND platform = ?'
            args.append(site)
        if family:
            where += ' AND role_family = ?'
            args.append(family)
        if q:
            where += ' AND (role_title LIKE ? OR company LIKE ? OR location LIKE ?)'
            args += [f'%{q}%'] * 3
        tab_counts = {r[0]: r[1] for r in conn.execute(f'SELECT {JOB_TAB} AS tab, COUNT(*) FROM jobs' + where + ' GROUP BY 1', args)}
        tab_counts['all'] = sum(tab_counts.values())
        if decision in ('apply', 'review', 'skip', 'applied', 'unscored', 'in_progress', 'removed'):
            where += f' AND {JOB_TAB} = ?'
            args.append(decision)
        order = ' ORDER BY COALESCE(fit_score, -1) DESC, COALESCE(posted_before, created_at) DESC, id DESC' if sort == 'score' else ' ORDER BY COALESCE(posted_before, created_at) DESC, id DESC'
        total = conn.execute('SELECT COUNT(*) FROM jobs' + where, args).fetchone()[0]
        rows = [dict(r) for r in conn.execute('SELECT * FROM jobs' + where + order + ' LIMIT 300', args)]
        for r in rows:
            r['reasons'] = _json.loads(r.get('fit_reasons') or '[]')
            r['breakdown'] = _json.loads(r.get('fit_breakdown') or '[]')
            r['manual'] = r['platform'] in manual_sites
        fam_labels = _fam_labels()
        sources: dict = {}
        if rows:
            ids = ','.join((str(r['id']) for r in rows))
            for s in conn.execute(f'SELECT * FROM job_sources WHERE job_id IN ({ids}) ORDER BY id'):
                sources.setdefault(s['job_id'], []).append(s)
        sites = [r[0] for r in conn.execute('SELECT DISTINCT platform FROM jobs ORDER BY platform')]
        emails = conn.execute('SELECT status, COUNT(*) AS n FROM alert_emails GROUP BY status').fetchall()
        unknown = conn.execute("SELECT * FROM alert_emails WHERE status = 'unknown_format' ORDER BY id DESC LIMIT 20").fetchall()
        cv_names = {r['label']: r['display_name'] for r in conn.execute('SELECT label, display_name FROM cv_versions')}
        applied = {r['job_id']: dict(r) for r in conn.execute('SELECT a.job_id, a.state, a.id, a.method, a.hurdle_type, a.hurdle_reason FROM applications a ORDER BY a.id')} if rows else {}
        try:
            busy = request.app.state.forms.busy_ids()
        except Exception:
            busy = set()
        return render(request, 'jobs.html', jobs=rows, sources=sources, sites=sites, site=site, q=q, decision=decision, family=family, sort=sort, tab_counts=tab_counts, total=total, busy=busy, fam_labels=fam_labels, cv_names=cv_names, applied=applied, form_methods=FORM_METHODS, msg=msg, error=error, email_counts={r['status']: r['n'] for r in emails}, unknown=unknown, gmail_ready=bool(cfg.gmail and any((has_credentials(cfg.account_credentials(a)) for a in cfg.gmail.accounts))))

    @app.post('/jobs/scan')
    def jobs_scan(dry_run: Optional[str]=Form(None), conn: sqlite3.Connection=Depends(get_conn)):
        from .discovery import scan_gmail
        from .mail.imap_client import GmailAuthError, GmailError
        try:
            s = scan_gmail(conn, cfg, dry_run=bool(dry_run), actor='me')
        except (GmailAuthError, GmailError) as exc:
            return redirect('/jobs?error=' + quote(str(exc)))
        msg = f'{s['emails']} alert emails checked · {s['new_jobs']} new jobs · {s['merged_jobs']} already known · {s.get('unknown_format', 0)} unknown format'
        if s.get('scored'):
            sc = s['scored']
            msg += f' · scored: {sc['apply']} apply, {sc['review']} review, {sc['skip']} skip'
        if s.get('scoring_error'):
            msg += ' · scoring failed: ' + s['scoring_error']
        if s['account_errors']:
            msg += ' · ' + '; '.join((f'{k}: login failed' for k in s['account_errors']))
        return redirect('/jobs?msg=' + quote(msg))

    @app.get('/applications', response_class=HTMLResponse)
    def applications(request: Request, msg: str='', error: str='', kind: str='email', conn: sqlite3.Connection=Depends(get_conn)):
        import json as _json
        kind = kind if kind in APP_KINDS else 'email'
        kind_sql = f"CASE WHEN a.method = 'email' THEN 'email' WHEN a.method = 'google_form' THEN 'google_form' WHEN a.method IN ({','.join('?' * len(FORM_METHODS))}) THEN 'career' ELSE 'lni' END"
        counts = {r[0]: r[1] for r in conn.execute(f'SELECT {kind_sql} k, COUNT(*) FROM applications a JOIN jobs j ON j.id = a.job_id GROUP BY k', FORM_METHODS)}
        counts['all'] = sum(counts.values())
        where = '' if kind == 'all' else f' WHERE {kind_sql} = ?'
        args = list(FORM_METHODS) + [kind] if where else []
        rows = [dict(r) for r in conn.execute(f'SELECT a.*, j.role_title, j.company, j.location, j.fit_score, j.platform, j.source_url FROM applications a JOIN jobs j ON j.id = a.job_id{where} ORDER BY a.id DESC LIMIT 300', args)]
        replies_by_app: dict = {}
        for rp in conn.execute('SELECT * FROM replies WHERE application_id IS NOT NULL ORDER BY received_at DESC'):
            replies_by_app.setdefault(rp['application_id'], []).append(dict(rp))
        for r in rows:
            r['warning_list'] = _json.loads(r.get('warnings') or '[]')
            r['replies'] = replies_by_app.get(r['id'], [])
        waiting = conn.execute("SELECT COUNT(*) FROM jobs j WHERE j.apply_email IS NOT NULL AND j.status = 'new' AND j.fit_decision = 'apply' AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.company_role = j.dedupe_key)").fetchone()[0]
        from .replies import KIND_LABEL
        return render(request, 'applications.html', rows=rows, waiting=waiting, msg=msg, error=error, kind_label=KIND_LABEL, follow_days=cfg.follow_up.after_days, form_methods=FORM_METHODS, kind=kind, kinds=APP_KINDS, kind_counts=counts)

    @app.post('/applications/{app_id}/followup-sent')
    def followup_sent(app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .followups import mark_followup_sent
        try:
            mark_followup_sent(conn, app_id, actor='me')
        except ValueError as exc:
            return redirect('/applications?error=' + quote(str(exc)))
        return redirect('/applications?msg=' + quote('Follow-up marked as sent.'))

    @app.get('/inbox', response_class=HTMLResponse)
    def inbox(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import bookmarklet
        rows = [dict(r) for r in conn.execute('SELECT c.*, j.role_title AS job_title, j.company AS job_company, j.fit_score, j.fit_decision, j.status AS job_status FROM captures c LEFT JOIN jobs j ON j.id = c.job_id ORDER BY c.id DESC LIMIT 40')]
        for r in rows:
            r['x'] = json.loads(r['extracted'] or '{}')
        from .fillnow import recent
        return render(request, 'inbox.html', rows=rows, bookmarklet=bookmarklet(cfg), msg=msg, error=error, links=recent(conn), worker=request.app.state.forms.status(), llm_ready=_llm_ready())

    @app.post('/inbox')
    def inbox_add(url: str=Form(''), text: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import CaptureError, new_capture
        try:
            cid = new_capture(conn, cfg, kind='paste', url=url, text=text)
        except CaptureError as exc:
            return redirect('/inbox?error=' + quote(str(exc)))
        return redirect(f'/inbox/{cid}')

    @app.get('/fill', response_class=HTMLResponse)
    def fill_page_view(msg: str='', error: str=''):
        q = '&'.join((x for x in ('msg=' + quote(msg) if msg else '', 'error=' + quote(error) if error else '') if x))
        return redirect('/inbox' + ('?' + q if q else ''))

    @app.post('/inbox/add')
    def add_anything(request: Request, what: str=Form('auto'), url: str=Form(''), text: str=Form(''), company: str=Form(''), role: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import CaptureError, new_capture
        from .fillnow import FillError, fill_from_link, looks_like_form
        url, text = (url.strip(), text.strip())
        if not url and re.fullmatch('https?://\\S+', text):
            url, text = (text, '')
        is_form = what == 'form' or (what == 'auto' and url and looks_like_form(url))
        if is_form:
            if not url:
                return redirect('/inbox?error=' + quote("Paste the application form's link."))
            try:
                got = fill_from_link(conn, cfg, url, company=company, role=role, post=text)
            except FillError as exc:
                return redirect('/inbox?error=' + quote(str(exc)))
            state = request.app.state.forms.add_paste(got['job_id'])
            return redirect('/inbox?msg=' + quote(f'{got['company']} · {got['role']}: {state}. It opens filled in its own tab in the Jarbis Chrome window and stays open: finish anything left, read it, and press Submit there.'))
        try:
            cid = new_capture(conn, cfg, kind='paste', url=url, text=text)
        except CaptureError as exc:
            return redirect('/inbox?error=' + quote(str(exc)))
        return redirect(f'/inbox/{cid}')

    @app.post('/inbox/reopen/{job_id}')
    def reopen_link(request: Request, job_id: int):
        state = request.app.state.forms.add_paste(job_id)
        return redirect('/inbox?msg=' + quote(f'Opening it again: {state}.'))

    @app.post('/fill')
    def fill_submit(request: Request, url: str=Form(''), company: str=Form(''), role: str=Form(''), post: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        from .fillnow import FillError, fill_from_link
        try:
            got = fill_from_link(conn, cfg, url, company=company, role=role, post=post)
        except FillError as exc:
            return redirect('/inbox?error=' + quote(str(exc)))
        state = request.app.state.forms.add_paste(got['job_id'])
        return redirect('/inbox?msg=' + quote(f'{got['company']} · {got['role']}: {state}. It opens filled in its own tab in the Jarbis Chrome window and stays open: finish anything left, read it, and press Submit there.'))

    @app.get('/capture')
    def capture_link(token: str='', url: str='', title: str='', text: str='', kind: str='bookmarklet', conn: sqlite3.Connection=Depends(get_conn)):
        import hmac
        from .capture import CaptureError, capture_token, new_capture
        if not hmac.compare_digest(token, capture_token(cfg)):
            return HTMLResponse("This capture link isn't valid. Copy the bookmarklet again from the Inbox page.", status_code=403)
        kind = 'phone' if kind == 'phone' else 'bookmarklet'
        fetch = False
        t = (text or '').strip()
        if not url and re.fullmatch('https?://\\S+', t):
            url, text, fetch = (t, '', True)
        try:
            cid = new_capture(conn, cfg, kind=kind, url=url, title=title, text=text, fetch=fetch)
        except CaptureError as exc:
            return redirect('/inbox?error=' + quote(str(exc)))
        return redirect(f'/inbox/{cid}')

    @app.get('/inbox/{cid}', response_class=HTMLResponse)
    def inbox_review(request: Request, cid: int, error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import FIELDS, SITE_BY_HOST
        row = conn.execute('SELECT * FROM captures WHERE id = ?', (cid,)).fetchone()
        if row is None:
            return redirect('/inbox?error=' + quote("That capture doesn't exist."))
        row = dict(row)
        x = json.loads(row['extracted'] or '{}')
        job = dict(conn.execute('SELECT * FROM jobs WHERE id = ?', (row['job_id'],)).fetchone()) if row['job_id'] else None
        if job:
            job['reasons'] = json.loads(job.get('fit_reasons') or '[]')
            job['breakdown'] = json.loads(job.get('fit_breakdown') or '[]')
            job['applied'] = conn.execute('SELECT id, state FROM applications WHERE job_id = ?', (job['id'],)).fetchone()
        return render(request, 'capture.html', c=row, x=x, fields=FIELDS, job=job, error=error, form_methods=FORM_METHODS, msg=request.query_params.get('msg', ''))

    @app.post('/inbox/{cid}')
    async def inbox_save(request: Request, cid: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import FIELDS, CaptureError, discard_capture, save_capture
        form = await request.form()
        action = form.get('action', 'save')
        if action == 'discard':
            discard_capture(conn, cid)
            return redirect('/inbox?msg=' + quote('Discarded.'))
        try:
            r = save_capture(conn, cfg, cid, {k: form.get(k) for k in FIELDS}, applied=action == 'save_applied')
        except CaptureError as exc:
            return redirect(f'/inbox/{cid}?error=' + quote(str(exc)))
        job = r.get('job') or {}
        if job.get('apply_email') and action != 'save_applied' and (not r.get('application_id')):

            def draft(job_id=job['id']):
                from .db import connect as _connect
                from .emails import create_email_drafts
                c2 = _connect(cfg.db_path)
                try:
                    create_email_drafts(c2, cfg, job_ids=[job_id], actor='me')
                except Exception as exc:
                    from .scheduler import _log_line
                    _log_line(cfg, f'capture draft for job {job_id} failed: {exc}')
                finally:
                    c2.close()
            threading.Thread(target=draft, daemon=True).start()
            return redirect(f'/inbox/{cid}?msg=' + quote('Saved. The application email is being drafted now.'))
        return redirect(f'/inbox/{cid}')

    @app.post('/inbox/{cid}/applied')
    def inbox_applied(cid: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .capture import record_applied
        row = conn.execute('SELECT c.job_id, j.apply_method, j.platform FROM captures c JOIN jobs j ON j.id = c.job_id WHERE c.id = ?', (cid,)).fetchone()
        if row:
            record_applied(conn, row['job_id'], row['apply_method'] if row['apply_method'] != 'unknown' else row['platform'])
        return redirect(f'/inbox/{cid}')

    def _hurdle_rows(conn: sqlite3.Connection) -> list:
        from .forms.runner import HURDLE_LABEL
        rows = [dict(r) for r in conn.execute("SELECT a.*, j.role_title, j.company, j.source_url, j.apply_url, j.fit_score FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state IN ('blocked', 'uncertain') ORDER BY COALESCE(a.hurdle_at, a.updated_at), a.id")]
        for r in rows:
            r['label'] = HURDLE_LABEL.get(r['hurdle_type'] or '', r['hurdle_type'] or r['state'])
            r['link'] = r.get('hurdle_link') or r.get('form_url') or r.get('apply_url') or r.get('source_url')
            r['retry'] = r['state'] != 'uncertain' and r['hurdle_type'] not in ('manual_platform', 'captcha', 'sensitive_id', 'closed')
            r['browser'] = r['hurdle_type'] in ('login', 'account_creation')
        return rows

    @app.get('/hurdles', response_class=HTMLResponse)
    def hurdles(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.questions import open_groups
        try:
            for_you_n = len(_for_you_waiting(request, conn))
        except Exception:
            for_you_n = None
        return render(request, 'hurdles.html', rows=_hurdle_rows(conn), msg=msg, error=error, for_you_n=for_you_n, questions=len(open_groups(conn)), hand=byhand.progress(conn, cfg), worker=request.app.state.forms.status())

    def _how_many(count) -> int:
        try:
            return max(1, min(50, int(count)))
        except (TypeError, ValueError):
            return 10

    def _for_you_waiting(request, conn) -> List[int]:
        from .engine import for_you_queue
        busy = request.app.state.forms.busy_ids()
        return [j for j in for_you_queue(conn, cfg) if j not in busy]

    @app.post('/hurdles/fill-all-again')
    def hurdles_fill_all(request: Request, count: str=Form('10'), conn: sqlite3.Connection=Depends(get_conn)):
        busy = request.app.state.forms.busy_ids()
        rows = [r[0] for r in conn.execute("SELECT a.job_id FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state = 'blocked' AND a.method != 'email' AND a.hurdle_type IN ('unknown_question', 'error', 'manual_step') AND COALESCE(a.hurdle_reason, '') != 'filled for you to submit' ORDER BY j.fit_score DESC, a.id")]
        rows = list(dict.fromkeys((j for j in rows if j not in busy)))
        n = _how_many(count)
        for jid in rows[:n]:
            request.app.state.forms.add(jid, keep_open=False, trigger='resume')
        left = len(rows) - min(n, len(rows))
        return redirect('/hurdles?msg=' + quote(f'Filling {min(n, len(rows))} form{('' if min(n, len(rows)) == 1 else 's')} again, one after another (nothing is submitted); {left} more after these. Questions still open afterwards are on the Questions page.'))

    @app.post('/hurdles/stop-opening')
    def hurdles_stop(request: Request):
        n = request.app.state.forms.stop()
        return redirect('/hurdles?msg=' + quote(f"Stopped: {n} form{('' if n == 1 else 's')} that hadn't opened yet won't open. Tabs already open stay open."))

    @app.post('/hurdles/open-for-you')
    def hurdles_open_for_you(request: Request, count: str=Form('10'), conn: sqlite3.Connection=Depends(get_conn)):
        waiting = _for_you_waiting(request, conn)
        ids = waiting[:_how_many(count)]
        if ids:
            request.app.state.forms.add_batch(ids)
        left = len(waiting) - len(ids)
        return redirect('/hurdles?msg=' + quote(f"Opening {len(ids)} career-site form{('' if len(ids) == 1 else 's')} (best fit first), each in its own tab, filled. Press Submit in any tab; confirmations are recorded by themselves. {left} more waiting: ask for the next ones whenever you're ready." if ids else 'No career-site forms are waiting for you.'))

    @app.post('/applications/{app_id}/approve')
    def application_approve(app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .emails import approve_email
        try:
            approve_email(conn, cfg, app_id, actor='me')
        except ValueError as exc:
            return redirect('/applications?error=' + quote(str(exc)))
        return redirect('/applications?msg=' + quote('Approved: it goes out at the next run (email window permitting).'))

    @app.post('/hurdles/{app_id}/{action}')
    def hurdle_action(request: Request, app_id: int, action: str, conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.runner import mark_applied, skip_application
        row = conn.execute('SELECT a.*, j.apply_url, j.source_url FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.id = ?', (app_id,)).fetchone()
        if row is None:
            return redirect('/hurdles?error=' + quote("That application doesn't exist."))
        worker = request.app.state.forms
        if action == 'applied':
            mark_applied(conn, app_id)
            return redirect('/hurdles?msg=' + quote('Recorded as applied by you.'))
        if action == 'skip':
            skip_application(conn, app_id)
            return redirect('/hurdles?msg=' + quote('Skipped.'))
        if action == 'browser':
            worker.open(row['hurdle_link'] or row['form_url'] or row['apply_url'] or row['source_url'])
            return redirect('/hurdles?msg=' + quote('The Jarbis browser is opening. Sign in there, close the window, then press Done.'))
        if action == 'done':
            if row['state'] == 'uncertain':
                return redirect('/hurdles?error=' + quote('Uncertain submissions are never retried: check it yourself.'))
            if row['method'] == 'email':
                from .emails import redo_draft
                try:
                    redo_draft(conn, cfg, row['job_id'], actor='me')
                except Exception as exc:
                    return redirect('/hurdles?error=' + quote(str(exc)))
                return redirect('/hurdles?msg=' + quote('Email draft made again.'))
            worker.add(row['job_id'], keep_open=True, trigger='resume')
            return redirect('/hurdles?msg=' + quote('Filling the form again from the start. The browser window opens on your Mac; nothing is submitted.'))
        raise HTTPException(status_code=404)

    @app.post('/jobs/{job_id}/remove')
    def job_remove(job_id: int, back: str=Form('/jobs'), conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.runner import skip_application
        if conn.execute('SELECT 1 FROM jobs WHERE id = ?', (job_id,)).fetchone() is None:
            raise HTTPException(status_code=404)
        for a in conn.execute("SELECT id FROM applications WHERE job_id = ? AND state IN ('draft', 'ready', 'blocked', 'uncertain')", (job_id,)).fetchall():
            skip_application(conn, a['id'])
        with conn:
            conn.execute("UPDATE jobs SET status = 'dismissed', updated_at = ? WHERE id = ? AND status != 'applied'", (utcnow(), job_id))
            audit.log(conn, 'me', 'job.removed', 'job', job_id, {})
        return redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote("Removed: it's under Removed if you change your mind."))

    @app.post('/jobs/{job_id}/restore')
    def job_restore(job_id: int, back: str=Form('/jobs?decision=removed'), conn: sqlite3.Connection=Depends(get_conn)):
        with conn:
            conn.execute("UPDATE jobs SET status = 'new', updated_at = ? WHERE id = ? AND status = 'dismissed'", (utcnow(), job_id))
            audit.log(conn, 'me', 'job.restored', 'job', job_id, {})
        return redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote('Put back on your lists.'))

    @app.post('/jobs/{job_id}/fill')
    def job_fill(request: Request, job_id: int, back: str=Form('/jobs'), conn: sqlite3.Connection=Depends(get_conn)):
        job = conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
        if job is None:
            raise HTTPException(status_code=404)
        from .capture import site_of
        link = job['apply_url'] or job['source_url']
        if not link or site_of(link) in manual_sites:
            return redirect(back + ('&' if '?' in back else '?') + 'error=' + quote('This job has no form the assistant may open (LinkedIn, Naukri and iimjobs are done by hand).'))
        r = request.app.state.forms.add(job_id, keep_open=True)
        return redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote('Filling the form in the Jarbis browser on your Mac (nothing is submitted). It moves to the In progress tab, and to Applied once you submit it.' if r == 'queued' else 'That form is already being filled.'))

    @app.get('/questions', response_class=HTMLResponse)
    def questions_page(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.questions import open_groups
        from .forms import suggest as SG
        from .forms.questions import by_wording
        groups = open_groups(conn)
        return render(request, 'questions.html', groups=[g for g in groups if not g['suggestion_status']], suggested=[g for g in by_wording(groups) if g['suggestion_status']], msg=msg, error=error, suggesting=SG._running.locked(), last_suggest=SG.STATE.get('result'))

    @app.post('/questions/suggest')
    def questions_suggest():
        from .forms import suggest as SG
        started = SG.run_in_background(cfg)
        return redirect('/questions?msg=' + quote('Claude is reading your open questions and suggesting answers from your profile (a few minutes). Reload this page to see them.' if started else 'Already working on it: reload in a minute.'))

    @app.post('/questions/save-ticked')
    async def questions_save_ticked(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from .forms import suggest as SG
        form = await request.form()
        picks = []
        for key in form.getlist('pick'):
            ids = [int(x) for x in str(form.get(f'ids_{key}') or '').split(',') if x.strip().isdigit()]
            choices = form.getlist(f'choice_{key}')
            answer = ' | '.join(choices) if choices else str(form.get(f'answer_{key}') or '')
            picks.append({'ids': ids, 'answer': answer, 'dismiss': form.get(f'dismiss_{key}') == '1'})
        if not picks:
            return redirect('/questions?error=' + quote('Nothing was ticked.'))
        r = SG.save_ticked(conn, picks)
        text = f'Saved {r['saved']} answer{('' if r['saved'] == 1 else 's')} to your answer bank (used on every form from now on)' + (f'; dismissed {r['dismissed']} unreadable question{('' if r['dismissed'] == 1 else 's')}' if r['dismissed'] else '') + '.'
        if r['errors']:
            text += ' Not saved: ' + '; '.join(r['errors'][:3])
        return redirect('/questions?msg=' + quote(text))

    @app.post('/questions/answer')
    async def questions_answer(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.questions import answer_group, dismiss
        form = await request.form()
        ids = [int(x) for x in form.getlist('ids') if str(x).isdigit()]
        if not ids:
            return redirect('/questions?error=' + quote('Nothing to answer.'))
        if form.get('action') == 'dismiss':
            dismiss(conn, ids)
            return redirect('/questions?msg=' + quote('Dismissed. Those applications stay on the hurdle list.'))
        answer = form.get('answer') or ''
        if form.getlist('choice'):
            answer = ' | '.join(form.getlist('choice'))
        try:
            out = answer_group(conn, ids, answer)
        except ValueError as exc:
            return redirect('/questions?error=' + quote(str(exc)))
        jobs = [r[0] for r in conn.execute(f'SELECT job_id FROM applications WHERE id IN ({','.join('?' * len(out['ready']))})', out['ready'])] if out['ready'] else []
        for jid in jobs:
            request.app.state.forms.add(jid, keep_open=False, trigger='resume')
        text = 'Saved to the answer bank.'
        if jobs:
            text += f' Filling {len(jobs)} form{('' if len(jobs) == 1 else 's')} again (nothing is submitted).'
        return redirect('/questions?msg=' + quote(text))

    @app.get('/applications/{app_id}/form', response_class=HTMLResponse)
    def application_form(request: Request, app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        a = conn.execute('SELECT a.*, j.role_title, j.company, j.source_url FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.id = ?', (app_id,)).fetchone()
        if a is None:
            raise HTTPException(status_code=404)
        runs = [dict(r) for r in conn.execute('SELECT * FROM form_runs WHERE application_id = ? ORDER BY id DESC', (app_id,))]
        for r in runs:
            r['field_list'] = json.loads(r['fields'] or '[]')
            r['note_list'] = json.loads(r['notes'] or '[]')
            r['shot_count'] = len(json.loads(r['screenshots'] or '[]'))
        timeline = conn.execute("SELECT * FROM audit_log WHERE entity_type = 'application' AND entity_id = ? ORDER BY id DESC LIMIT 50", (app_id,)).fetchall()
        return render(request, 'form_run.html', a=dict(a), runs=runs, timeline=timeline, worker=request.app.state.forms.status())

    @app.get('/forms/shot/{run_id}/{n}')
    def form_shot(run_id: int, n: int, conn: sqlite3.Connection=Depends(get_conn)):
        row = conn.execute('SELECT screenshots FROM form_runs WHERE id = ?', (run_id,)).fetchone()
        shots = json.loads(row['screenshots'] or '[]') if row else []
        if not 0 <= n < len(shots):
            raise HTTPException(status_code=404)
        p = Path(shots[n]).resolve()
        from .forms.runner import forms_dir
        if forms_dir(cfg).resolve() not in p.parents or not p.exists():
            raise HTTPException(status_code=404)
        return FileResponse(p, media_type='image/png')

    @app.post('/applications/{app_id}/applied')
    def application_applied(app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .forms.runner import FormError, mark_applied
        try:
            mark_applied(conn, app_id)
        except FormError as exc:
            return redirect('/applications?error=' + quote(str(exc)))
        return redirect(f'/applications/{app_id}/form')

    @app.post('/applications/{app_id}/refill')
    def application_refill(request: Request, app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        row = conn.execute('SELECT job_id FROM applications WHERE id = ?', (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        request.app.state.forms.add(row['job_id'], keep_open=True)
        return redirect(f'/applications/{app_id}/form')

    def _start_careers(request: Request, **kw) -> bool:
        from .careers.run import _running, run_careers
        if _running.locked():
            return False
        prog = request.app.state.careers_progress
        prog.clear()
        prog.update({'running': True, 'started': utcnow(), 'kind': 'find' if kw.get('detect_limit') else 'check'})

        def progress(s):
            prog.update({k: s.get(k) for k in ('tried', 'found', 'companies', 'kept', 'new') if k in s})

        def work():
            try:
                r = run_careers(cfg, trigger='me', progress=progress, **kw)
                prog.update({'last': r.get('text'), 'status': r.get('status')})
            finally:
                prog['running'] = False
        threading.Thread(target=work, name='job-assistant-careers', daemon=True).start()
        return True

    @app.get('/companies', response_class=HTMLResponse)
    def companies_page(request: Request, q: str='', status: str='', ats: str='', msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from .careers.run import last_check
        where, args = (' WHERE 1=1', [])
        if q:
            where += ' AND (name LIKE ? OR aliases LIKE ? OR sector LIKE ?)'
            args += [f'%{q}%'] * 3
        if status:
            where += ' AND status = ?'
            args.append(status)
        if ats:
            where += ' AND ats = ?'
            args.append(ats)
        rows = [dict(r) for r in conn.execute('SELECT * FROM companies' + where + " ORDER BY source = 'profile' DESC, jobs_kept DESC, name LIMIT 600", args)]
        counts = {r[0]: r[1] for r in conn.execute('SELECT ats, COUNT(*) FROM companies GROUP BY ats')}
        statuses = {r[0]: r[1] for r in conn.execute('SELECT status, COUNT(*) FROM companies GROUP BY status')}
        jobs_from = conn.execute("SELECT COUNT(*) FROM jobs WHERE company_id IS NOT NULL AND status = 'new'").fetchone()[0]
        last = last_check(conn)
        if last and last.get('summary'):
            try:
                last['text'] = json.loads(last['summary']).get('text')
            except ValueError:
                last['text'] = last['summary']
        xlsx = cfg.placements_xlsx
        return render(request, 'companies.html', rows=rows, q=q, status=status, ats=ats, counts=counts, statuses=statuses, total=sum(counts.values()), jobs_from=jobs_from, last=last, prog=request.app.state.careers_progress, msg=msg, error=error, xlsx_exists=bool(xlsx and xlsx.exists()), xlsx_name=xlsx.name if xlsx else '')

    @app.post('/companies/import')
    def companies_import(conn: sqlite3.Connection=Depends(get_conn)):
        from .careers.companies import import_companies
        xlsx = cfg.placements_xlsx
        try:
            out = import_companies(conn, cfg, xlsx if xlsx and xlsx.exists() else None)
        except Exception as exc:
            return redirect('/companies?error=' + quote(f"Couldn't read {(xlsx.name if xlsx else 'the dataset')}: {exc}"))
        return redirect('/companies?msg=' + quote(f'{out['new']} new companies ({out['placements']} from the placement dataset, {out['profile']} from PROFILE.md); {out['seeded']} known feeds.'))

    @app.post('/companies/run')
    def companies_run(request: Request, what: str=Form('check')):
        kw = {'detect_limit': 100000} if what == 'find' else {'detect_limit': 0} if what == 'check_only' else {}
        if not _start_careers(request, **kw):
            return redirect('/companies?error=' + quote('A careers check is already running.'))
        return redirect('/companies?msg=' + quote('Looking up career feeds for every company with none (this takes about half an hour; you can keep using the dashboard).' if what == 'find' else "Checking every company's careers feed now."))

    @app.post('/companies/find-with-claude')
    def companies_find_with_claude(request: Request):
        from .careers.ai_find import _running as ai_running, describe, find_feeds
        if ai_running.locked():
            return redirect('/companies?error=' + quote('Claude is already searching.'))
        prog = request.app.state.careers_progress

        def work():
            prog.update({'running': True, 'started': utcnow(), 'kind': 'claude'})
            try:
                r = find_feeds(cfg, progress=lambda s: prog.update({'tried': s['asked'], 'found': s['found']}))
                prog.update({'last': describe(r), 'status': r.get('status')})
                from .scheduler import _log_line
                _log_line(cfg, '[careers] ' + describe(r))
            finally:
                prog['running'] = False
            if r.get('found'):
                from .careers.run import run_careers
                run_careers(cfg, trigger='me', detect_limit=0)
        threading.Thread(target=work, name='job-assistant-careers', daemon=True).start()
        return redirect('/companies?msg=' + quote("Claude is searching the web for each company's careers site (about 5 at a time; this takes a while and costs about 2 cents a company). New feeds are checked for jobs as soon as it finishes."))

    @app.post('/companies/add')
    def companies_add(name: str=Form(''), careers_url: str=Form(''), conn: sqlite3.Connection=Depends(get_conn)):
        from .careers.companies import set_feed, upsert_company
        if not name.strip():
            return redirect('/companies?error=' + quote("Give the company's name."))
        with conn:
            cid, _new = upsert_company(conn, {'name': name.strip()}, 'me')
        if careers_url.strip():
            set_feed(conn, cid, 'html', None, careers_url.strip(), 'me')
        return redirect('/companies?q=' + quote(name.strip()) + '&msg=' + quote('Added.'))

    @app.post('/companies/{cid}')
    def company_edit(cid: int, ats: str=Form('unknown'), board: str=Form(''), careers_url: str=Form(''), enabled: Optional[str]=Form(None), back: str=Form('/companies'), conn: sqlite3.Connection=Depends(get_conn)):
        from .careers.companies import set_feed
        row = conn.execute('SELECT * FROM companies WHERE id = ?', (cid,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        if ats not in ('greenhouse', 'lever', 'ashby', 'workday', 'html', 'none', 'unknown'):
            ats = 'unknown'
        if ats == 'workday' and 'myworkdayjobs.com' not in careers_url:
            return redirect(back + ('&' if '?' in back else '?') + 'error=' + quote("For Workday, paste the company's myworkdayjobs.com link as the careers page."))
        if (ats, board or None, careers_url or None) != (row['ats'], row['board'], row['careers_url']):
            set_feed(conn, cid, ats, board.strip(), careers_url.strip(), 'me')
        with conn:
            conn.execute('UPDATE companies SET enabled = ?, updated_at = ? WHERE id = ?', (1 if enabled else 0, utcnow(), cid))
        return redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote(f'Saved {row['name']}.'))

    @app.post('/companies/{cid}/check')
    def company_check(request: Request, cid: int, back: str=Form('/companies')):
        if not _start_careers(request, company_ids=[cid]):
            return redirect(back + ('&' if '?' in back else '?') + 'error=' + quote('A careers check is already running.'))
        return redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote('Checking that company now; reload in a minute.'))

    @app.get('/sending', response_class=HTMLResponse)
    def sending(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from . import engine as E
        now = dt.datetime.now(dt.timezone.utc)
        attention = [dict(r) for r in conn.execute("SELECT a.*, j.role_title, j.company FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.state IN ('uncertain', 'failed') ORDER BY a.updated_at DESC")]
        return render(request, 'sending.html', rows=E.preview(conn, cfg, now, limit=60), checks=E.e2e_status(conn), done=E.sent_today(conn, cfg, now), cap=E.caps(conn, cfg, now), window_email=E.in_window(cfg, 'email', now), attention=attention, msg=msg, error=error)

    @app.post('/applications/{app_id}/retry')
    def application_retry(app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .engine import allow_retry
        try:
            allow_retry(conn, app_id)
        except ValueError as exc:
            return redirect('/sending?error=' + quote(str(exc)))
        return redirect('/sending?msg=' + quote('It will be tried again at the next run.'))

    @app.get('/phone', response_class=HTMLResponse)
    def phone_page(request: Request):
        from .capture import capture_token
        base = (cfg.server.public_url or '').rstrip('/')
        return render(request, 'phone.html', base=base, token=capture_token(cfg))

    @app.post('/replies/seen')
    def replies_seen(conn: sqlite3.Connection=Depends(get_conn)):
        with conn:
            conn.execute('UPDATE replies SET seen = 1 WHERE seen = 0')
        return redirect('/')

    @app.get('/summaries', response_class=HTMLResponse)
    def summaries(request: Request, msg: str='', error: str='', show: Optional[int]=None, conn: sqlite3.Connection=Depends(get_conn)):
        from .summary import collect, recipient, render as render_summary
        rows = [dict(r) for r in conn.execute("SELECT * FROM summaries WHERE status != 'preview' ORDER BY id DESC LIMIT 60")]
        subject, body = render_summary(collect(conn, cfg), cfg)
        return render(request, 'summaries.html', rows=rows, preview_subject=subject, preview_body=body, to=recipient(cfg), at=cfg.schedule.summary_time, show=show, msg=msg, error=error)

    @app.post('/summary/send')
    def summary_send(conn: sqlite3.Connection=Depends(get_conn)):
        from .mail.imap_client import GmailError
        from .summary import send_summary
        try:
            r = send_summary(conn, cfg, trigger='manual')
        except GmailError as exc:
            return redirect('/summaries?error=' + quote(str(exc)))
        if r['status'] != 'sent':
            return redirect('/summaries?error=' + quote(r['error'] or 'Not sent.'))
        return redirect('/summaries?msg=' + quote(f'Summary sent to {r['to']}.'))

    def _hand_pick(conn: sqlite3.Connection, p: dict, default_ctc: float, cvs: dict) -> dict:
        p = dict(p)
        site = byhand.SITE_NAME.get(p['platform'], p['platform'])
        p['site_name'] = site
        p['from_email'] = p['source_url'].startswith('https://mail.google.com/')
        p['open_label'] = 'Open the email and apply from there' if p['from_email'] else f'Open on {site}'
        p['ctc'] = byhand.expected_ctc(p.get('salary_text'), default_ctc)
        p['state_label'] = byhand.STATE_LABEL.get(p['pick_state'], '')
        cv = cvs.get(p.get('cv_label') or 'general')
        if not (cv and cv['file_path']):
            cv = cvs.get('general') if cvs.get('general') and cvs['general']['file_path'] else None
        p['cv'] = cv
        return p

    def _hand_picks(conn: sqlite3.Connection, picks: list) -> list:
        default_ctc = byhand.default_expected(conn, cfg.person.expected_ctc_default)
        cvs = {r['label']: dict(r) for r in conn.execute('SELECT * FROM cv_versions')}
        return [_hand_pick(conn, p, default_ctc, cvs) for p in picks]

    @app.get('/by-hand', response_class=HTMLResponse)
    def by_hand(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        byhand.ensure_today(conn, cfg, actor='me')
        from . import postscan as _ps
        return render(request, 'byhand.html', picks=_hand_picks(conn, byhand.today_list(conn, cfg)), li_day=_ps.linkedin_searches(cfg, 'past-24h'), li_week=_ps.linkedin_searches(cfg, 'past-week'), scans=_ps.recent(conn), li=_li_state(conn), hand=byhand.progress(conn, cfg), panel=byhand.answers_panel(conn), fam_labels=_fam_labels(), sites=[byhand.SITE_NAME.get(s, s) for s in cfg.manual_list.platforms], msg=msg, error=error)

    @app.post('/by-hand/more')
    def by_hand_more(conn: sqlite3.Connection=Depends(get_conn)):
        added = byhand.add_more(conn, cfg, actor='me')
        text = f'Added {added} more.' if added else 'Nothing more to add right now: every other match on these sites is already on a list or done.'
        return redirect('/by-hand?msg=' + quote(text))

    def _li_state(conn: sqlite3.Connection) -> dict:
        from . import linkedin_auto as L
        lr = L.last(conn)
        last_local = dt.datetime.fromisoformat(lr['ts']).astimezone(L._tz(cfg)).strftime('%d %b, %H:%M') if lr else ''
        return {'on': L.is_on(conn, cfg), 'needs_you': L.needs_you(conn), 'last': lr, 'last_local': last_local, 'next': L.next_time(conn, cfg), 'times': cfg.linkedin.times, 'running': L._running.locked(), 'per_run': cfg.linkedin.searches_per_run}

    @app.post('/by-hand/linkedin/{action}')
    def by_hand_linkedin(action: str, conn: sqlite3.Connection=Depends(get_conn)):
        from . import linkedin_auto as L
        if action in ('on', 'off'):
            L.set_on(conn, action == 'on')
            return redirect('/by-hand?msg=' + quote("Automatic LinkedIn reading is on: Jarbis's Chrome opens at " + ', '.join(cfg.linkedin.times) + '. Sign in to LinkedIn there first (button on this card).' if action == 'on' else 'Automatic LinkedIn reading is off.') + '#linkedin-scan')
        if action == 'sign-in':
            try:
                L.open_sign_in(cfg)
            except Exception as exc:
                return redirect('/by-hand?error=' + quote(f"Couldn't open Jarbis's Chrome: {exc}") + '#linkedin-scan')
            return redirect('/by-hand?msg=' + quote("Jarbis's Chrome is opening at LinkedIn's sign-in page. Sign in yourself (tick 'Remember me'), then quit that Chrome window with Cmd+Q and press 'I've signed in'.") + '#linkedin-scan')
        if action == 'resume':
            L.clear_needs_you(conn)
            return redirect('/by-hand?msg=' + quote('Thanks: automatic LinkedIn reading carries on.') + '#linkedin-scan')
        if action == 'run-now':
            threading.Thread(target=lambda: L.run(cfg, trigger='me', client_factory=getattr(app.state, 'gmail_factory', None)), name='job-assistant-linkedin', daemon=True).start()
            return redirect('/by-hand?msg=' + quote(f"Reading {cfg.linkedin.searches_per_run} LinkedIn searches now in Jarbis's Chrome (a few minutes). Reload this page to see what it found.") + '#linkedin-scan')
        return redirect('/by-hand?error=' + quote('Unknown action.'))

    @app.post('/by-hand/open-tabs')
    def by_hand_open_tabs(count: int=Form(10), conn: sqlite3.Connection=Depends(get_conn)):
        n = max(1, min(int(count or 10), 30))
        day = byhand.local_date(cfg)
        key = f'byhand.opened.{day}'
        row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        opened = set(json.loads(row[0])) if row else set()
        picks = [p for p in byhand.today_list(conn, cfg) if p.get('pick_state', p.get('state')) == 'todo' and p['pick_id'] not in opened]
        if not picks:
            byhand.add_more(conn, cfg, actor='me')
            picks = [p for p in byhand.today_list(conn, cfg) if p.get('pick_state', p.get('state')) == 'todo' and p['pick_id'] not in opened]
        todo = picks[:n]
        for p in todo:
            open_in_chrome(p.get('source_url') or '')
            opened.add(p['pick_id'])
        with conn:
            conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (key, json.dumps(sorted(opened)), utcnow()))
            audit.log(conn, 'me', 'byhand.open_tabs', details={'opened': [p['pick_id'] for p in todo]})
        return redirect('/by-hand?msg=' + quote(f'Opened {len(todo)} job{('' if len(todo) == 1 else 's')} in Chrome. Apply there, then mark each one here.' if todo else 'Nothing left to open today.'))

    @app.post('/by-hand/{pick_id}/{action}')
    def by_hand_mark(pick_id: int, action: str, request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        try:
            pick = byhand.mark(conn, cfg, pick_id, action, actor='me')
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        if is_htmx(request):
            return render(request, '_pick.html', p=_hand_picks(conn, [pick])[0], hand=byhand.progress(conn, cfg), fam_labels=_fam_labels(), oob=True)
        return redirect(f'/by-hand#pick-{pick_id}')

    @app.post('/applications/{app_id}/sent')
    def application_sent(app_id: int, conn: sqlite3.Connection=Depends(get_conn)):
        from .emails import mark_sent
        try:
            mark_sent(conn, cfg, app_id=app_id, note='marked as sent on the Applications page', actor='me')
        except ValueError as exc:
            return redirect('/applications?error=' + quote(str(exc)))
        return redirect('/applications?msg=' + quote('Marked as sent.'))

    @app.post('/applications/draft')
    def applications_draft(job_id: Optional[int]=Form(None), back: str=Form('/applications'), conn: sqlite3.Connection=Depends(get_conn)):
        from .emails import EmailRulesError, create_email_drafts
        from .mail.imap_client import GmailAuthError, GmailError
        back = back if back.startswith('/') else '/applications'
        sep = '&' if '?' in back else '?'
        try:
            s = create_email_drafts(conn, cfg, job_ids=[job_id] if job_id else None, actor='me')
        except (EmailRulesError, GmailAuthError, GmailError) as exc:
            return redirect(back + sep + 'error=' + quote(str(exc)))
        text = f'{s['drafted']} email draft(s) saved in Gmail'
        if s['blocked']:
            text += f' · {s['blocked']} blocked (no CV file)'
        if s['skipped_cap']:
            text += f' · {s['skipped_cap']} left for tomorrow (daily email cap {s['cap']})'
        if not s['eligible']:
            text = 'Nothing to draft: no job with an address in its post is waiting.'
        return redirect(back + sep + 'msg=' + quote(text))

    @app.post('/settings/auto-send-email')
    def settings_auto_send_email(on: str=Form('0'), back: str=Form('/settings'), conn: sqlite3.Connection=Depends(get_conn)):
        from . import engine as E
        back = back if back.startswith('/') and (not back.startswith('//')) else '/settings'
        sep = '&' if '?' in back else '?'
        try:
            text = E.set_auto_send_email(cfg, conn, on == '1')
        except ValueError as exc:
            return redirect(back + sep + 'error=' + quote(str(exc)))
        return redirect(back + sep + 'msg=' + quote(text))

    @app.post('/settings/alerts/{action}')
    def settings_alerts(action: str, conn: sqlite3.Connection=Depends(get_conn)):
        from . import alerts as AL
        if action == 'setup':
            if not AL.topic(cfg):
                AL.make_topic(cfg)
                with conn:
                    audit.log(conn, 'me', 'settings.alerts_setup')
            return redirect('/settings?msg=' + quote('Phone alerts are set up: follow the three steps in the Phone alerts card.') + '#alerts')
        if action == 'test':
            how = AL.notify(cfg, 'Jarbis test alert', 'Phone alerts work. Interview and assessment replies will show up like this.', cfg.server.public_url.rstrip('/') + '/settings#alerts' if cfg.server.public_url else '')
            ok = not how.startswith('failed')
            return redirect('/settings?' + ('msg=' if ok else 'error=') + quote(f'Test alert sent ({how}).' if ok else f"The test alert didn't go out: {how}") + '#alerts')
        return redirect('/settings?error=' + quote('Unknown action.'))

    @app.post('/settings/cv-design')
    def settings_cv_design(design: str=Form('designed'), conn: sqlite3.Connection=Depends(get_conn)):
        from . import cv_tune as T
        try:
            T.set_design(conn, design)
        except ValueError:
            return redirect('/settings?error=' + quote('Unknown CV design.'))
        return redirect('/settings?msg=' + quote(f'Tuned CVs are now built as: {T.DESIGNS[design]}.'))

    @app.post('/settings/websearch-run')
    def settings_websearch_run(conn: sqlite3.Connection=Depends(get_conn)):
        from . import websearch as W
        if cfg.search.provider == 'none':
            return redirect('/settings?error=' + quote('Web search is off: set search.provider in config.yaml (claude or brave) first.'))
        if W._running.locked():
            return redirect('/settings?msg=' + quote('A web search is already running.'))

        def work():
            from .scheduler import _log_line
            r = W.run(cfg, trigger='manual')
            _log_line(cfg, f'[websearch] {r.get('status')}: {r.get('text') or ''}')
        threading.Thread(target=work, name='job-assistant-websearch', daemon=True).start()
        return redirect('/settings?msg=' + quote('Web search started: results appear on Jobs (source: web search).'))

    @app.post('/settings/auto-open')
    def settings_auto_open(on: str=Form('0'), back: str=Form('/hurdles'), conn: sqlite3.Connection=Depends(get_conn)):
        from . import engine as E
        back = back if back.startswith('/') and (not back.startswith('//')) else '/hurdles'
        sep = '&' if '?' in back else '?'
        try:
            text = E.set_auto_open(cfg, conn, on == '1')
        except ValueError as exc:
            return redirect(back + sep + 'error=' + quote(str(exc)))
        return redirect(back + sep + 'msg=' + quote(text))

    @app.post('/applications/check-sent')
    def applications_check_sent(conn: sqlite3.Connection=Depends(get_conn)):
        from .mail.imap_client import GmailAuthError, GmailError
        from .sent_check import check_now
        try:
            s = check_now(conn, cfg, actor='me')
        except (GmailAuthError, GmailError) as exc:
            return redirect('/applications?error=' + quote(f'Gmail: {exc}'))
        if s['marked']:
            names = ', '.join((f'{m['company']} ({m['matched_by']})' for m in s['marked']))
            text = f'Found in Gmail Sent and marked sent: {names}.'
        else:
            text = f'Checked {s['checked']} unsent email application(s): none of them is in your Gmail Sent yet.'
        if s['errors']:
            text += ' Problems: ' + '; '.join(s['errors'])
        return redirect('/applications?msg=' + quote(text))

    @app.post('/jobs/score')
    def jobs_score(conn: sqlite3.Connection=Depends(get_conn)):
        from .scoring import RulesError, score_jobs
        try:
            sc = score_jobs(conn, cfg, actor='me')
        except RulesError as exc:
            return redirect('/jobs?error=' + quote(str(exc)))
        return redirect('/jobs?msg=' + quote(f'Re-scored {sc['scored']} jobs: {sc['apply']} apply · {sc['review']} review · {sc['skip']} skip · {sc['expired']} expired'))

    @app.get('/audit', response_class=HTMLResponse)
    def audit_page(request: Request, action: str='', conn: sqlite3.Connection=Depends(get_conn)):
        actions = [r[0] for r in conn.execute('SELECT DISTINCT action FROM audit_log ORDER BY action')]
        return render(request, 'audit.html', rows=audit.recent(conn, 300, action or None), actions=actions, action=action)

    @app.get('/settings', response_class=HTMLResponse)
    def settings(request: Request, error: str='', msg: str='', conn: sqlite3.Connection=Depends(get_conn)):
        from . import ai_assist as AIA
        from . import llm as _llm
        raw = cfg.source.read_text(encoding='utf-8') if cfg.source and cfg.source.exists() else ''
        from . import claude_plan as _plan
        purpose_of = {'form_answers': ['form_answers', 'suggest_answers'], 'scoring': ['job_scoring'], 'cv_choice': ['job_scoring'], 'inbox_posts': ['read_post'], 'alert_emails': ['read_alert'], 'emails': ['write_email'], 'consent': ['form_answers'], 'find_feeds': ['find_feeds'], 'web_posts': ['web_posts'], 'cv_tuning': ['tune_cv']}
        spend = {r[0]: (r[1], r[2] or 0) for r in conn.execute("SELECT purpose, COUNT(*), SUM(cost_usd) FROM llm_calls WHERE ts >= date('now', '-7 day') GROUP BY 1")}
        ai_rows = []
        for key, (label, desc) in AIA.FEATURES.items():
            calls = sum((spend.get(p, (0, 0))[0] for p in purpose_of[key]))
            usd = sum((spend.get(p, (0, 0))[1] for p in purpose_of[key]))
            ai_rows.append({'key': key, 'label': label, 'desc': desc, 'mode': AIA.mode(conn, cfg, key), 'calls': calls, 'usd': usd, 'shared': key in AIA.SHARED, 'web': key in AIA.WEB_FEATURES, 'parent': AIA.FEATURES[AIA.SHARED[key]][0] if key in AIA.SHARED else ''})
        from . import websearch as _ws
        from .scoring import unchecked_count as _unchecked_count
        from . import cv_tune as _cvt
        from . import alerts as _alerts
        ws_last = _ws.last(conn)
        return render(request, 'settings.html', raw=raw, error=error, msg=msg, seeded=profile_is_seeded(conn), ws_last=ws_last, db_path=cfg.db_path, profile_md=cfg.profile_md, cvs_dir=cfg.cvs_dir, ai_rows=ai_rows, ai_key=_llm.available(cfg), ai_today=_llm.spent_today(conn, cfg), plan_cli=_plan.find_cli(), plan_today=_plan.calls_today(conn, cfg), cv_design=_cvt.design(conn), cv_designs=_cvt.DESIGNS, alert_topic=_alerts.topic(cfg), alert_url=_alerts.subscribe_url(cfg), plan_cap=cfg.ai.plan_daily_calls, plan_week=_plan.calls_since(conn, 7), plan_rest=(lambda at: _plan.resting_text(at, cfg) if at else None)(_plan.paused_until(conn)), unchecked=_unchecked_count(conn, cfg) if cfg.ai.catch_up else 0, modes=AIA.MODES, mode_label=AIA.MODE_LABEL, aic=__import__('app.ai_connect', fromlist=['view']).view(conn, cfg), upd=__import__('app.updater', fromlist=['status']).status(conn, cfg), ai_budget=cfg.llm.daily_budget_usd, ai_models=(cfg.ai.fast_model, cfg.ai.write_model, cfg.forms_ai.model))

    @app.post('/settings/claude-plan/test')
    def settings_plan_test(conn: sqlite3.Connection=Depends(get_conn)):
        from . import claude_plan as _plan
        from . import llm as _llm
        tool = {'name': 'check', 'description': "Say you're working.", 'input_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}, 'model': {'type': 'string'}}, 'required': ['ok']}}
        try:
            got = _plan.call(conn, cfg, purpose='plan_test', model=cfg.ai.fast_model, system='Answer the check: ok = true, and the name of the model you are.', messages=[{'role': 'user', 'content': 'Are you working?'}], tools=[tool], timeout=120)
            inp = _llm.tool_input(got, 'check')
            msg = f'Claude plan works ({_plan.version() or 'Claude Code'}; answered by {inp.get('model') or 'Claude'}).'
            return redirect('/settings?msg=' + quote(msg) + '#claude')
        except _llm.LLMError as exc:
            return redirect('/settings?error=' + quote(f"Claude plan isn't working yet: {exc}") + '#claude')

    @app.post('/settings/open-extensions')
    def settings_open_extensions():
        import subprocess
        import sys
        if sys.platform == 'darwin':
            subprocess.run(['open', '-a', 'Google Chrome', 'chrome://extensions'], capture_output=True)
        elif sys.platform == 'win32':
            from .forms.runner import chrome_exe
            if chrome_exe():
                subprocess.Popen([chrome_exe(), 'chrome://extensions'])
        return redirect('/settings?msg=' + quote(f"Chrome's extensions page is open: turn on Developer mode, press 'Load unpacked' and choose {cfg.root / 'chrome-extension'}.") + '#extension')

    @app.post('/update/check')
    def update_check(conn: sqlite3.Connection=Depends(get_conn)):
        from . import updater as U
        s = U.check(conn, cfg)
        if s.get('error'):
            return redirect('/settings?error=' + quote(s['error']) + '#updates')
        st = U.status(conn, cfg)
        return redirect('/settings?msg=' + quote(f'Version {st['latest']} is ready to install.' if st['newer'] else 'You have the latest version.') + '#updates')

    @app.post('/update/install')
    def update_install(conn: sqlite3.Connection=Depends(get_conn)):
        from . import updater as U
        try:
            to = U.install(conn, cfg)
        except U.UpdateError as exc:
            return redirect('/settings?error=' + quote(str(exc)) + '#updates')
        return redirect('/settings?msg=' + quote(f'Updating to {to}: Jarbis restarts by itself in a minute or two. Your profile, CVs and settings stay as they are.') + '#updates')

    @app.post('/settings/ai-connection')
    async def settings_ai_connection(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from . import ai_connect
        form = await request.form()
        ok, msg = ai_connect.from_form(conn, cfg, form)
        with conn:
            audit.log(conn, 'me', 'settings.ai_connection', details={'kind': form.get('kind'), 'ok': ok})
        if ok:
            ok, msg = ai_connect.test(conn, cfg)
        return redirect('/settings?' + ('msg=' if ok else 'error=') + quote(msg) + '#claude')

    @app.post('/settings/ai')
    async def settings_ai(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from . import ai_assist as AIA
        form = await request.form()
        changed = []
        every = form.get('all')
        for key in AIA.FEATURES:
            how = every if every in AIA.MODES else form.get(key)
            if how in AIA.MODES and how != AIA.mode(conn, cfg, key):
                AIA.set_mode(conn, key, how)
                changed.append(f'{AIA.FEATURES[key][0]}: {AIA.MODE_LABEL[how]}')
        if changed:
            with conn:
                audit.log(conn, 'me', 'settings.ai', details={'changed': changed})
        return redirect('/settings?msg=' + quote('Saved: ' + ', '.join(changed) if changed else 'Nothing changed.') + '#claude')
    from .person import PersonError

    @app.exception_handler(PersonError)
    async def no_profile_yet(request: Request, exc: PersonError):
        if request.method == 'GET' and 'application/json' not in request.headers.get('accept', ''):
            return redirect('/setup?error=' + quote('Set up your profile first (steps 1–5).'))
        return JSONResponse({'detail': str(exc)}, status_code=409)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if 'application/json' in request.headers.get('accept', ''):
            return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
        if exc.status_code == 204:
            return Response(status_code=204)
        return render(request, 'error.html', status_code=exc.status_code, status=exc.status_code, detail=exc.detail)
    from .ext_api import add_routes as _ext_routes
    _ext_routes(app, cfg)
    return app
