from __future__ import annotations
import datetime as dt
import json
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable, Dict, List, Optional
from .. import audit
from ..capture import site_of
from ..config import Config
from ..cvs import cv_file_path
from ..db import utcnow
from .answers import Answerer, Context, Decision, Field, norm
from .ai import answer_page
from .page import SEARCH_AT, click_next, click_submit, combobox_options, confirmation, detect_hurdle, fill_field, gform_upload, next_button, read_page, settle, submit_button, validation_errors
NEVER_OPEN = {'linkedin', 'naukri', 'iimjobs'}
FORM_METHOD = {'google_form': 'google_form', 'greenhouse': 'greenhouse', 'lever': 'lever', 'workday': 'workday', 'ashby': 'other_ats'}
HURDLE_LABEL = {'login': 'Sign-in needed', 'captcha': 'CAPTCHA', 'account_creation': 'Account creation', 'unknown_question': 'Questions to answer', 'manual_platform': 'Apply by hand', 'sensitive_id': 'ID / bank number asked', 'manual_step': 'Something to do yourself', 'error': 'Error', 'closed': 'Form closed', 'no_cv': 'No CV uploaded'}
_busy = threading.Lock()
NEEDS_YOU = re.compile('needs you first|answers not verified|no Submit button')

class FormError(Exception):
    pass

@contextmanager
def browser_session(cfg: Config, headless: Optional[bool]=None):
    try:
        from playwright.sync_api import Error as PWError, sync_playwright
    except ImportError as exc:
        raise FormError("Playwright isn't installed yet: run step6.sh first.") from exc
    profile = cfg.resolve(cfg.browser.profile_dir)
    profile.mkdir(parents=True, exist_ok=True)
    if _profile_in_use(profile):
        raise FormError("The Jarbis browser is still running. On a Mac, closing its window isn't enough: click that Chrome window and press Cmd+Q to quit it, then try again.")
    pw = sync_playwright().start()
    kw = dict(user_data_dir=str(profile), headless=cfg.browser.headless if headless is None else headless, viewport=None if not (cfg.browser.headless if headless is None else headless) else {'width': 1280, 'height': 900}, accept_downloads=False, args=['--no-first-run', '--no-default-browser-check'])
    ctx = None
    try:
        try:
            if cfg.browser.channel:
                import sys
                extra = {'ignore_default_args': ['--use-mock-keychain']} if sys.platform == 'darwin' else {}
                ctx = pw.chromium.launch_persistent_context(channel=cfg.browser.channel, **kw, **extra)
            else:
                ctx = pw.chromium.launch_persistent_context(**kw)
        except PWError:
            if not cfg.browser.channel:
                raise
            ctx = pw.chromium.launch_persistent_context(**kw)
        ctx.set_default_timeout(cfg.browser.page_timeout_seconds * 1000)
        yield ctx
    finally:
        try:
            if ctx is not None:
                ctx.close()
        finally:
            pw.stop()
EMBED_RX = 'greenhouse\\.io/embed/job_app|job-boards(\\.eu)?\\.greenhouse\\.io/.+/embed|jobs\\.lever\\.co/.+/apply|jobs\\.ashbyhq\\.com/.+/application|myworkdayjobs\\.com|smartrecruiters\\.com/.+/apply|docs\\.google\\.com/forms'
EMBED_JS = "(rx) => {\n  const re = new RegExp(rx, 'i');\n  const f = [...document.querySelectorAll('iframe[src]')].find(f => re.test(f.src));\n  return f ? f.src : null;\n}"

def forms_dir(cfg: Config) -> Path:
    return cfg.db_path.parent / 'forms'

def _profile_in_use(profile: Path) -> bool:
    import os
    if os.name == 'nt':
        lf = profile / 'lockfile'
        if not lf.exists():
            return False
        try:
            with open(lf, 'a'):
                return False
        except PermissionError:
            return True
        except OSError:
            return False
    lock = profile / 'SingletonLock'
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    try:
        pid = int(target.rsplit('-', 1)[-1])
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True

def form_url(job: Dict) -> Optional[str]:
    for u in (job.get('apply_url'), job.get('source_url')):
        if u and u.startswith(('http://', 'https://')):
            return u
    return None

def _cv_for(conn: sqlite3.Connection, cfg: Config, job: Dict) -> Optional[str]:
    rows = {r['label']: r for r in conn.execute('SELECT * FROM cv_versions WHERE file_path IS NOT NULL')}
    row = rows.get(job.get('cv_label') or 'general') or rows.get('general')
    if row is None:
        return None
    src = cv_file_path(cfg, row)
    if not src.exists():
        return None
    up = forms_dir(cfg) / 'upload'
    up.mkdir(parents=True, exist_ok=True)
    dst = up / cfg.cv_file_name
    shutil.copyfile(src, dst)
    return str(dst)

def _application(conn: sqlite3.Connection, job: Dict, method: str, url: Optional[str]) -> Dict:
    row = conn.execute('SELECT * FROM applications WHERE company_role = ?', (job['dedupe_key'],)).fetchone()
    now = utcnow()
    if row is None:
        with conn:
            aid = conn.execute("INSERT INTO applications (job_id, company_role, method, state, form_url, test_mode, created_at, updated_at) VALUES (?, ?, ?, 'draft', ?, 1, ?, ?)", (job['id'], job['dedupe_key'], method, url, now, now)).lastrowid
        row = conn.execute('SELECT * FROM applications WHERE id = ?', (aid,)).fetchone()
    return dict(row)

def _block(conn, app_id: int, hurdle: str, action: str, link: Optional[str], actor: str, reason: str='') -> None:
    now = utcnow()
    with conn:
        conn.execute("UPDATE applications SET state = 'blocked', hurdle_type = ?, hurdle_reason = ?, hurdle_action = ?, hurdle_link = ?, hurdle_at = COALESCE(CASE WHEN hurdle_type = ? THEN hurdle_at END, ?), note = NULL, updated_at = ? WHERE id = ?", (hurdle, reason or HURDLE_LABEL.get(hurdle, hurdle), action, link, hurdle, now, now, app_id))
        audit.log(conn, actor, 'application.blocked', 'application', app_id, {'hurdle': hurdle, 'action': action, 'link': link})

def _save_questions(conn, app: Dict, job: Dict, unknown: List[Field]) -> int:
    now, n = (utcnow(), 0)
    with conn:
        for f in unknown:
            cur = conn.execute("INSERT INTO questions (application_id, job_id, text, norm, kind, options, required, created_at, draft, draft_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (application_id, norm) DO UPDATE SET status = CASE WHEN status = 'dismissed' THEN status ELSE 'open' END, options = excluded.options, kind = excluded.kind, draft = excluded.draft, draft_note = excluded.draft_note", (app['id'], job['id'], f.label, norm(f.label), f.kind, json.dumps(f.options, ensure_ascii=False), 1 if f.required else 0, now, getattr(f, 'draft', None) or None, getattr(f, 'draft_note', None) or None))
            n += cur.rowcount
    return n

def _shot(page, folder: Path, name: str) -> Optional[str]:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    try:
        page.screenshot(path=str(path), full_page=True)
    except Exception:
        return None
    return str(path)

def _still_there(page, f: Field, raw: Dict) -> Dict:
    try:
        if page.locator(f'[data-ja="{f.id}"]').count() > 0:
            return raw
        fields, _b, _g = read_page(page)
    except Exception:
        return raw
    same = [(g, r) for g, r in fields if g.label == f.label and g.kind == f.kind]
    if len(same) != 1:
        return raw
    f.id = same[0][0].id
    return same[0][1]

def fill_page(page, answerer: Answerer, ctx: Context, ai: Optional[Callable]=None) -> Dict:
    fields, buttons, gform = read_page(page)
    done, unknown, hurdles, notes, ai_notes = ([], [], [], [], [])
    for f, raw in fields:
        if f.kind == 'combobox':
            try:
                f.options = combobox_options(page, f)
            except Exception:
                f.options = []
            f.searchable = not f.options or len(f.options) >= SEARCH_AT
    plan = []
    for f, raw in fields:
        d = None if f.kind in ('gfile', 'grid', 'unsupported') else answerer.decide(f, ctx)
        plan.append((f, raw, d))
    if ai is not None:
        open_fields = [f for f, raw, d in plan if d is not None and d.action == 'unknown' and f.label]
        if open_fields:
            decided = [(f, d) for f, raw, d in plan if d is not None and d.action == 'fill']
            got, note = ai(open_fields, decided)
            if note:
                ai_notes.append(note)
            plan = [(f, raw, got.get(f.id, d) if d is not None and d.action == 'unknown' else d) for f, raw, d in plan]
    for f, raw, d in plan:
        if f.kind == 'gfile':
            if f.required or re.search('resume|\\bcv\\b|curriculum', norm(f.label)):
                if ctx.cv_path and gform_upload(page, f, ctx.cv_path):
                    done.append({'label': f.label, 'kind': f.kind, 'required': f.required, 'status': 'filled', 'value': f'file: {Path(ctx.cv_path).name}', 'source': 'resume'})
                    continue
                notes.append(f'Upload your CV ({(Path(ctx.cv_path).name if ctx.cv_path else getattr(answerer.data.get('_cfg'), 'cv_file_name', None) or 'your CV')}) in "{f.label}" yourself: Google Forms uploads go through Google Drive.')
            done.append({'label': f.label, 'kind': f.kind, 'required': f.required, 'status': 'left', 'value': '', 'source': ''})
            continue
        if f.kind in ('grid', 'unsupported'):
            if f.required:
                unknown.append(f)
            done.append({'label': f.label, 'kind': f.kind, 'required': f.required, 'status': 'unknown' if f.required else 'skipped', 'value': '', 'source': ''})
            continue
        rec = {'label': f.label, 'kind': f.kind, 'required': f.required, 'status': d.action, 'value': '', 'source': d.source, 'options': f.options[:30] if f.is_choice else []}
        if d.action == 'fill':
            try:
                raw = _still_there(page, f, raw)
                rec['value'] = fill_field(page, f, raw, d.value)
                rec['status'] = 'filled'
                if d.note:
                    rec['note'] = d.note
            except Exception as exc:
                rec['status'], rec['error'] = ('error', f'{type(exc).__name__}: {str(exc)[:200]}')
                if f.required:
                    notes.append(f'''Fill "{f.label}" yourself (the assistant couldn't: {str(exc)[:80]}).''')
        elif d.action == 'unknown':
            if d.draft:
                f.draft, f.draft_note = (d.draft, d.note)
                rec['draft'] = d.draft
            if f.required or d.draft:
                unknown.append(f)
            else:
                rec['status'] = 'skipped'
        elif d.action == 'hurdle':
            hurdles.append((d.hurdle, d.note))
        elif d.action == 'leave':
            notes.append(d.note)
        if d.note and d.action in ('unknown', 'skip') and f.required:
            rec['note'] = d.note
        done.append(rec)
    return {'fields': done, 'unknown': unknown, 'hurdles': hurdles, 'notes': notes, 'buttons': buttons, 'gform': gform, 'ai_notes': ai_notes}

def run_form(conn: sqlite3.Connection, cfg: Config, job_id: int, *, actor: str='me', trigger: str='me', keep_open: bool=False, session: Optional[Callable]=None, wait_closed: Optional[Callable]=None, submit_gate: Optional[Callable[[Dict], Optional[str]]]=None, page_factory: Optional[Callable]=None, defer: Optional[Callable]=None) -> Dict:
    job = conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
    if job is None:
        raise FormError(f"There's no job {job_id}.")
    job = dict(job)
    url = form_url(job)
    site = site_of(url) if url else job.get('platform')
    if url is None:
        raise FormError('This job has no form or application link.')
    method = FORM_METHOD.get(site) or (job.get('apply_method') if job.get('apply_method') in FORM_METHOD.values() else 'ats')
    if job.get('apply_method') == 'email' and job.get('apply_email'):
        raise FormError('This job is applied to by email (Applications → email drafts), not through a form.')
    app = _application(conn, job, method if site not in NEVER_OPEN else site, url)
    if app['state'] == 'submitted':
        return {'status': 'already_applied', 'application_id': app['id']}
    if app['state'] == 'uncertain' and trigger != 'you':
        return {'status': 'uncertain', 'application_id': app['id'], 'message': "The last submit wasn't confirmed: check it yourself; it's never retried."}
    if site in NEVER_OPEN:
        _block(conn, app['id'], 'manual_platform', f"Apply on {site.title()} yourself: open the job link in your Chrome and press 'Apply'; the Jarbis extension's toolbar button fills the form (press it again on each step). Check it and press Submit; the confirmation is recorded by itself.", url, actor)
        return {'status': 'blocked', 'hurdle': 'manual_platform', 'application_id': app['id']}
    if not _busy.acquire(blocking=False):
        return {'status': 'busy', 'application_id': app['id'], 'message': 'Another form is being filled. Try again when that window is closed.'}
    try:
        return _run(conn, cfg, job, app, url, actor=actor, trigger=trigger, keep_open=keep_open, session=session or (lambda: browser_session(cfg)), wait_closed=wait_closed, submit_gate=submit_gate, page_factory=page_factory, defer=defer)
    finally:
        _busy.release()

def _wait_closed(page, minutes: int, shot_path: Optional[Path]=None) -> Optional[Dict]:
    from .page import CONFIRMED
    deadline = time.time() + minutes * 60

    def body() -> str:
        try:
            return page.evaluate("() => document.body ? document.body.innerText : ''") or ''
        except Exception:
            return ''
    already = bool(CONFIRMED.search(body()))
    while time.time() < deadline:
        try:
            if page.is_closed():
                return None
            page.wait_for_timeout(1500)
            text = body()
            m = CONFIRMED.search(text)
            if m and (not already):
                shot = None
                if shot_path is not None:
                    try:
                        page.screenshot(path=str(shot_path), full_page=True)
                        shot = str(shot_path)
                    except Exception:
                        shot = None
                return {'url': page.url, 'text': text[max(0, m.start() - 200):m.end() + 400].strip(), 'shot': shot}
            if not m:
                already = False
        except Exception:
            return None
    return None

def _run(conn, cfg: Config, job: Dict, app: Dict, url: str, *, actor, trigger, keep_open, session, wait_closed, submit_gate=None, page_factory=None, defer=None) -> Dict:
    started = utcnow()
    with conn:
        run_id = conn.execute('INSERT INTO form_runs (application_id, job_id, trigger, started_at, url) VALUES (?, ?, ?, ?, ?)', (app['id'], job['id'], trigger, started, url)).lastrowid
        conn.execute('UPDATE applications SET form_url = ?, updated_at = ? WHERE id = ?', (url, started, app['id']))
        conn.execute("DELETE FROM questions WHERE application_id = ? AND status = 'open'", (app['id'],))
    folder = forms_dir(cfg) / f'app-{app['id']}'
    answerer = Answerer(conn, cfg)
    ctx = Context(job=job, cv_path=_cv_for(conn, cfg, job))
    pasted_run = trigger == 'paste'
    ctx.fill_drafts = pasted_run
    from .. import ai_assist as _AIA
    ai = (lambda open_fields, decided: answer_page(conn, cfg, ctx, open_fields, decided)) if _AIA.is_on(conn, cfg, 'form_answers') else None
    left_for_you: List[str] = []
    ai_notes: List[str] = []
    fields: List[Dict] = []
    notes: List[str] = []
    shots: List[str] = []
    outcome, hurdle, action, error, pages, final_url = ('error', None, None, None, 0, url)
    held, confirm, step, page, embedded, waited = (None, {}, 'starting the browser', None, False, False)
    by_you = False
    own_chrome = False
    try:
        with nullcontext(None) if page_factory else session() as bctx:
            try:
                page = page_factory() if page_factory else bctx.pages[0] if bctx.pages else bctx.new_page()
                step = 'opening the form'
                resp = page.goto(url, wait_until='domcontentloaded')
                settle(page)
                gone = resp is not None and resp.status in (404, 410)
                for pages in range(1, cfg.browser.max_pages + 1):
                    if gone:
                        hurdle, outcome = ('closed', 'blocked')
                        action = f'The application page no longer exists (HTTP {resp.status}): the role has closed. Nothing to do.'
                        break
                    final_url = page.url
                    step = f'reading page {pages}'
                    h = detect_hurdle(page)
                    if h:
                        hurdle, action = h
                        outcome = 'blocked'
                        shots.append(_shot(page, folder, f'run{run_id}-p{pages}-hurdle.png'))
                        if hurdle == 'login' and trigger != 'engine' and (actor != 'scheduler') and _google_signin(page) and OWN_CHROME(url):
                            action = GOOGLE_OWN_CHROME
                            left_for_you.append(GOOGLE_OWN_CHROME)
                            try:
                                page.close()
                            except Exception:
                                pass
                            own_chrome = True
                        elif pasted_run:
                            left_for_you.append(HURDLE_LABEL.get(hurdle, hurdle) + ': do it in the window')
                        break
                    step = f'filling page {pages}'
                    r = fill_page(page, answerer, ctx, ai=ai)
                    ai_notes += [n for n in r.get('ai_notes', []) if n not in ai_notes]
                    for rec in r['fields']:
                        rec['page'] = pages
                    fields += r['fields']
                    notes += [n for n in r['notes'] if n not in notes]
                    shots.append(_shot(page, folder, f'run{run_id}-p{pages}.png'))
                    if r['hurdles']:
                        hurdle, action = r['hurdles'][0]
                        outcome = 'blocked'
                        break
                    if r['unknown'] and pasted_run:
                        left_for_you += [f.label for f in r['unknown'] if f.label not in left_for_you]
                        if not next_button(r['buttons']) or any((getattr(f, 'required', False) for f in r['unknown'])):
                            outcome = 'filled'
                            break
                    elif r['unknown']:
                        n_q = _save_questions(conn, app, job, r['unknown'])
                        hurdle = 'unknown_question'
                        qs = '; '.join((f'"{f.label}"' for f in r['unknown'][:5]))
                        drafts = sum((1 for f in r['unknown'] if getattr(f, 'draft', None)))
                        action = f'Answer {len(r['unknown'])} question(s) on the Questions page ({qs})' + (f'; {drafts} have a draft from Claude to approve or edit' if drafts else '') + ". The form is filled again from the start once they're answered." + (' ' + ' '.join(ai_notes) if ai_notes else '')
                        outcome = 'blocked'
                        break
                    if not [f for f in r['fields'] if f['kind'] not in ('unsupported',)] and (not waited):
                        waited = True
                        try:
                            page.wait_for_selector('input:not([type=hidden]), textarea, select, [role=combobox]', timeout=10000)
                            page.wait_for_timeout(1500)
                            settle(page)
                            continue
                        except Exception:
                            pass
                    if not [f for f in r['fields'] if f['kind'] not in ('unsupported',)]:
                        frame = page.evaluate(EMBED_JS, EMBED_RX)
                        if frame and (not embedded):
                            embedded = True
                            step = 'opening the embedded application form'
                            page.goto(frame, wait_until='domcontentloaded')
                            settle(page)
                            continue
                        if not next_button(r['buttons']):
                            outcome, error = ('error', 'No application form was found on this page.')
                            break
                    nb = next_button(r['buttons'])
                    if nb:
                        before = page.url
                        step = f'pressing Next on page {pages}'
                        click_next(page, nb)
                        page.wait_for_timeout(800)
                        settle(page)
                        errs = validation_errors(page)
                        if errs and _same_page(page, r):
                            hurdle, outcome = ('error', 'blocked')
                            action = "The form didn't accept an answer: " + ' / '.join(errs[:3]) + '. Open the form and fix it yourself, or answer differently on the Questions page.'
                            shots.append(_shot(page, folder, f'run{run_id}-p{pages}-error.png'))
                            break
                        if page.url == before and _same_page(page, r):
                            outcome, error = ('error', "Pressing Next didn't move to another page.")
                            break
                        continue
                    outcome = 'filled'
                    held = submit_gate({'job': job, 'app': app, 'url': url, 'final_url': page.url, 'fields': fields, 'notes': notes}) if submit_gate else 'fill-only (trial mode)'
                    if held is None:
                        btn = submit_button(r['buttons'])
                        if btn is None:
                            held = 'no Submit button was found on the last page'
                        else:
                            with conn:
                                conn.execute('UPDATE form_runs SET submitted = 1 WHERE id = ?', (run_id,))
                                conn.execute('UPDATE applications SET attempted_at = ? WHERE id = ?', (utcnow(), app['id']))
                                audit.log(conn, actor, 'form.submit_clicked', 'application', app['id'], {'run_id': run_id, 'url': page.url, 'button': btn['text']})
                            try:
                                click_submit(page, btn)
                                verdict, text = confirmation(page)
                            except Exception as exc:
                                verdict, text = ('unclear', f'{type(exc).__name__}: {str(exc)[:200]}')
                            confirm = {'url': page.url, 'text': text, 'shot': _shot(page, folder, f'run{run_id}-confirmation.png')}
                            if verdict == 'confirmed':
                                outcome = 'submitted'
                            elif verdict == 'rejected':
                                outcome, hurdle = ('blocked', 'captcha' if 'CAPTCHA' in text else 'error')
                                action = 'The form refused the submission: ' + text + ". Open it, fix it and submit it yourself, then press 'I applied myself'."
                            else:
                                outcome = 'uncertain'
                    break
                else:
                    outcome, error = ('error', f'Stopped after {cfg.browser.max_pages} pages.')
                if pasted_run and outcome == 'error' and (page is not None) and (not page.is_closed()):
                    left_for_you.append(error or "the form didn't load as expected")
                    outcome = 'blocked'
                if own_chrome:
                    pass
                elif keep_open and outcome in ('filled', 'blocked') and (defer is not None):
                    defer(page, app['id'], job['id'], run_id, folder / f'run{run_id}-confirmation.png')
                elif keep_open and outcome in ('filled', 'blocked'):
                    if wait_closed is not None:
                        seen = wait_closed(page, cfg.browser.keep_open_minutes)
                    else:
                        seen = _wait_closed(page, cfg.browser.keep_open_minutes, folder / f'run{run_id}-confirmation.png')
                    if isinstance(seen, dict) and seen.get('text'):
                        outcome, hurdle, by_you = ('submitted', None, True)
                        confirm = seen
            except Exception:
                if page is not None:
                    shots.append(_shot(page, folder, f'run{run_id}-error.png'))
                raise
    except FormError:
        raise
    except Exception as exc:
        outcome, error = ('error', f'while {step}: {type(exc).__name__}: {str(exc).splitlines()[0][:300]}')
    shots = [s for s in shots if s]
    with conn:
        conn.execute('UPDATE form_runs SET finished_at = ?, outcome = ?, hurdle_type = ?, final_url = ?, pages = ?, fields = ?, notes = ?, screenshots = ?, error = ?, confirm_url = ?, confirm_text = ?, confirm_screenshot = ? WHERE id = ?', (utcnow(), outcome, hurdle, final_url, pages, json.dumps(fields, ensure_ascii=False), json.dumps(notes, ensure_ascii=False), json.dumps(shots), error, confirm.get('url'), confirm.get('text'), confirm.get('shot'), run_id))
    if pasted_run and outcome in ('filled', 'blocked') and (hurdle != 'closed'):
        now = utcnow()
        left = '; '.join((x[:80] for x in left_for_you[:8]))
        note = 'Filled from your link in its own Chrome tab' + (f'; left for you: {left}' if left else '') + '. Finish it and press Submit there; the confirmation is recorded by itself.'
        if own_chrome:
            note = GOOGLE_OWN_CHROME
        with conn:
            conn.execute("UPDATE applications SET state = 'draft', hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, hurdle_link = NULL, hurdle_at = NULL, note = ?, updated_at = ? WHERE id = ? AND state != 'submitted'", (note[:600], now, app['id']))
            audit.log(conn, actor, 'form.filled_for_you', 'application', app['id'], {'run_id': run_id, 'pages': pages, 'left_for_you': left_for_you[:10], 'url': final_url})
        return {'status': 'filled', 'application_id': app['id'], 'run_id': run_id, 'left_for_you': left_for_you, 'hurdle': None}
    if outcome in ('submitted', 'uncertain'):
        now = utcnow()
        auto = 1 if actor == 'scheduler' or trigger == 'engine' else 0
        with conn:
            if outcome == 'submitted':
                conn.execute("UPDATE applications SET state = 'submitted', sent_at = ?, auto = ?, note = ?, hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, updated_at = ? WHERE id = ?", (now, 0 if by_you else auto, 'submitted by you in the filled window; confirmation saved' if by_you else 'submitted; confirmation saved', now, app['id']))
                conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (now, job['id']))
            else:
                conn.execute("UPDATE applications SET state = 'uncertain', auto = ?, note = ?, hurdle_link = ?, hurdle_action = ?, hurdle_at = ?, updated_at = ? WHERE id = ?", (auto, 'Submit was clicked but no confirmation appeared', confirm.get('url') or url, "Submit was clicked but the page showed no confirmation. Check the form or your email for a confirmation, then press 'I applied myself' or 'Skip'. It is never retried.", now, now, app['id']))
            audit.log(conn, actor, f'form.{outcome}', 'application', app['id'], {'run_id': run_id, 'confirm_url': confirm.get('url'), 'confirm': (confirm.get('text') or '')[:300]})
    elif outcome == 'filled':
        now = utcnow()
        note = 'Filled, not submitted: check the form and submit it yourself' + (' (' + '; '.join(notes) + ')' if notes else '')
        if held and submit_gate:
            note = f'Filled, not submitted ({held})'
        needs = held if held and submit_gate and NEEDS_YOU.search(held) else '; '.join(notes) if notes and (not submit_gate) else None
        pasted = trigger in ('paste', 'you') or conn.execute("SELECT 1 FROM form_runs WHERE application_id = ? AND trigger = 'paste' LIMIT 1", (app['id'],)).fetchone()
        if pasted:
            _block(conn, app['id'], 'manual_step', ('Filled for you to submit' if trigger == 'you' else 'Filled from the link you pasted') + (f', except: {needs[:250]}' if needs else '') + ". Check it and press Submit yourself in the window it opened (press 'Done – fill it again' to reopen it), then press 'I applied myself'. If the window shows a confirmation, it is recorded by itself.", final_url or url, actor, reason='filled for you to submit' if trigger == 'you' else 'filled from your link')
        elif needs:
            _block(conn, app['id'], 'manual_step', f"The form is filled except what needs you: {needs[:300]}. Press 'Done – fill it again' (the form opens filled on your Mac), do that, check it and submit it yourself, then press 'I applied myself'.", final_url or url, actor, reason='needs you before submitting')
        else:
            with conn:
                conn.execute("UPDATE applications SET state = 'draft', hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, hurdle_link = NULL, hurdle_at = NULL, note = ?, updated_at = ? WHERE id = ?", (note, now, app['id']))
                audit.log(conn, actor, 'form.filled', 'application', app['id'], {'run_id': run_id, 'pages': pages, 'fields': sum((1 for f in fields if f['status'] == 'filled')), 'url': final_url, 'submitted': False})
    elif outcome == 'blocked':
        _block(conn, app['id'], hurdle, action, final_url or url, actor)
        if hurdle == 'closed':
            with conn:
                conn.execute("UPDATE jobs SET status = 'expired', updated_at = ? WHERE id = ? AND status != 'applied'", (utcnow(), job['id']))
    elif _transient(error) and _transient_streak(conn, app['id']) < TRANSIENT_TRIES:
        now = utcnow()
        with conn:
            conn.execute("UPDATE applications SET state = 'draft', hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, hurdle_at = NULL, note = ?, updated_at = ? WHERE id = ?", (f"The site couldn't be reached ({error[:120]}); it is tried again on the next run.", now, app['id']))
            audit.log(conn, actor, 'form.retry_later', 'application', app['id'], {'run_id': run_id, 'error': error})
    elif pasted_run:
        with conn:
            conn.execute("UPDATE applications SET state = 'draft', note = ?, updated_at = ? WHERE id = ? AND state != 'submitted'", (f"Couldn't open the form from your link ({(error or '')[:160]}). Press 'Open again' on the Mail and forms tab.", utcnow(), app['id']))
    else:
        _block(conn, app['id'], 'error', f"The form couldn't be filled ({error}). Open it and check, then press Done to try again.", final_url or url, actor)
    return {'status': outcome, 'application_id': app['id'], 'run_id': run_id, 'hurdle': hurdle, 'action': action, 'error': error, 'pages': pages, 'fields': fields, 'notes': notes, 'screenshots': shots, 'held': held, 'confirmation': confirm}
TRANSIENT = re.compile('while opening (the|the embedded) .*(net::ERR_|Timeout|timed out|ECONN)', re.I)
TRANSIENT_TRIES = 3

def _transient(error: Optional[str]) -> bool:
    return bool(error and TRANSIENT.search(error))

def _transient_streak(conn, app_id: int) -> int:
    n = 0
    for r in conn.execute('SELECT error FROM form_runs WHERE application_id = ? ORDER BY id DESC LIMIT ?', (app_id, TRANSIENT_TRIES + 1)):
        if not _transient(r[0]):
            break
        n += 1
    return n

def _same_page(page, r: Dict) -> bool:
    try:
        fields, _b, _g = read_page(page)
    except Exception:
        return False
    return [f.label for f, _ in fields] == [x['label'] for x in r['fields']]
CHROME_MAC = '/Applications/Google Chrome.app'

def chrome_exe() -> Optional[str]:
    import os
    for base in (os.environ.get('PROGRAMFILES'), os.environ.get('PROGRAMFILES(X86)'), os.environ.get('LOCALAPPDATA')):
        if base:
            p = Path(base) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if p.exists():
                return str(p)
    return None

def open_browser(cfg: Config, url: str, session: Optional[Callable]=None, wait_closed: Optional[Callable]=None, allow_never: bool=False) -> None:
    import subprocess
    import sys
    site = site_of(url)
    if site in NEVER_OPEN and (not allow_never):
        raise FormError(f'The assistant never opens {site.title()}.')
    profile = cfg.resolve(cfg.browser.profile_dir)
    if session is None and sys.platform == 'darwin' and Path(CHROME_MAC).exists():
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(['open', '-na', 'Google Chrome', '--args', f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check', url])
        return
    if session is None and sys.platform == 'win32' and chrome_exe():
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([chrome_exe(), f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check', url])
        return
    if not _busy.acquire(blocking=False):
        raise FormError('The browser is busy with another form.')
    try:
        with (session or (lambda: browser_session(cfg)))() as bctx:
            page = bctx.pages[0] if bctx.pages else bctx.new_page()
            page.goto(url, wait_until='domcontentloaded')
            (wait_closed or _wait_closed)(page, cfg.browser.keep_open_minutes)
    finally:
        _busy.release()

def mark_applied(conn: sqlite3.Connection, app_id: int, actor: str='me') -> None:
    row = conn.execute('SELECT * FROM applications WHERE id = ?', (app_id,)).fetchone()
    if row is None:
        raise FormError('No such application.')
    now = utcnow()
    with conn:
        conn.execute("UPDATE applications SET state = 'submitted', sent_at = COALESCE(sent_at, ?), hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, note = 'applied by you', updated_at = ? WHERE id = ?", (now, now, app_id))
        conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (now, row['job_id']))
        conn.execute("UPDATE questions SET status = 'dismissed' WHERE application_id = ? AND status = 'open'", (app_id,))
        audit.log(conn, actor, 'application.applied_by_you', 'application', app_id, {'method': row['method']})

def skip_application(conn: sqlite3.Connection, app_id: int, actor: str='me') -> None:
    now = utcnow()
    with conn:
        conn.execute("UPDATE applications SET state = 'failed', hurdle_reason = 'skipped by you', note = 'skipped', updated_at = ? WHERE id = ?", (now, app_id))
        conn.execute("UPDATE questions SET status = 'dismissed' WHERE application_id = ? AND status = 'open'", (app_id,))
        audit.log(conn, actor, 'application.skipped', 'application', app_id, {})

def record_by_you(conn: sqlite3.Connection, app_id: int, job_id: int, run_id: int, confirm: Dict) -> None:
    now = utcnow()
    with conn:
        conn.execute("UPDATE form_runs SET outcome = 'submitted', confirm_url = ?, confirm_text = ?, confirm_screenshot = ? WHERE id = ?", (confirm.get('url'), confirm.get('text'), confirm.get('shot'), run_id))
        conn.execute("UPDATE applications SET state = 'submitted', sent_at = ?, auto = 0, note = ?, hurdle_type = NULL, hurdle_reason = NULL, hurdle_action = NULL, updated_at = ? WHERE id = ?", (now, 'submitted by you in the filled tab; confirmation saved', now, app_id))
        conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (now, job_id))
        audit.log(conn, 'me', 'form.submitted', 'application', app_id, {'run_id': run_id, 'by_you': True, 'confirm_url': confirm.get('url'), 'confirm': (confirm.get('text') or '')[:300]})

class _Watch:

    def __init__(self, conn):
        self.conn, self.items = (conn, [])

    def add(self, page, app_id, job_id, run_id, shot_path):
        from .page import CONFIRMED
        text = _text(page)
        self.items.append({'page': page, 'app_id': app_id, 'job_id': job_id, 'run_id': run_id, 'shot': shot_path, 'already': bool(CONFIRMED.search(text)), 'errors': set(_errors(text)), 'url': _url(page)})

    def poll(self) -> int:
        from .page import CONFIRMED
        keep = []
        for it in self.items:
            page = it['page']
            try:
                if page.is_closed():
                    continue
                text = _text(page)
            except Exception:
                continue
            m = CONFIRMED.search(text)
            if m and (not it['already']):
                shot = None
                try:
                    page.screenshot(path=str(it['shot']), full_page=True)
                    shot = str(it['shot'])
                except Exception:
                    pass
                record_by_you(self.conn, it['app_id'], it['job_id'], it['run_id'], {'url': page.url, 'text': text[max(0, m.start() - 200):m.end() + 400].strip(), 'shot': shot})
                continue
            if not m:
                it['already'] = False
            new = [e for e in _errors(text) if e not in it['errors']]
            if new:
                it['errors'].update(new)
                shot = Path(str(it['shot'])).with_name(f'run{it['run_id']}-submit-error-{len(it['errors'])}.png')
                try:
                    page.screenshot(path=str(shot), full_page=True)
                except Exception:
                    shot = None
                record_submit_error(self.conn, it['app_id'], new, page.url, shot)
            keep.append(it)
        self.items = keep
        return len(keep)
GOOGLE_OWN_CHROME = "Google won't let anyone sign in inside Jarbis's browser (it's run by a program), so this form opened in your own Chrome, where you're signed in, and the Jarbis extension fills it there (or press its 'Fill' button). Check it and press Submit; the confirmation is recorded by itself."

def OWN_CHROME(url: str) -> bool:
    from ..ownchrome import open_in_chrome
    return open_in_chrome(re.split('#', url)[0] + '#ja-fill')

def _google_signin(page) -> bool:
    try:
        u = page.url or ''
    except Exception:
        return False
    return 'accounts.google.com' in u or 'ServiceLogin' in u
SUBMIT_ERROR = re.compile("[^\\n]{0,120}(there was an? (error|problem)|something went wrong|please try again|could ?n[o']t (be )?submit|unable to submit|failed to submit|error submitting|submission failed|verification failed|please wait for (your )?(resume|cv|file)|(this|the) field is required|is required\\b|please (complete|fill|select) (this|all|the required)|invalid (phone|email|number))[^\\n]{0,160}", re.I)

def _errors(text: str) -> List[str]:
    return [m.group(0).strip()[:240] for m in SUBMIT_ERROR.finditer(text or '')][:6]

def _url(page) -> str:
    try:
        return page.url
    except Exception:
        return ''

def record_submit_error(conn, app_id: int, errors: List[str], url: str, shot) -> None:
    now = utcnow()
    msg = 'The site showed an error when you pressed Submit: ' + ' | '.join(errors)[:400]
    with conn:
        conn.execute("UPDATE applications SET note = ?, updated_at = ? WHERE id = ? AND state != 'submitted'", (msg, now, app_id))
        audit.log(conn, 'system', 'application.submit_error', 'application', app_id, {'errors': errors, 'url': url, 'shot': str(shot) if shot else None})

def _text(page) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''") or ''
    except Exception:
        return ''

def fill_all_for_you(cfg: Config, job_ids: List[int], *, session: Optional[Callable]=None, minutes: Optional[float]=None, tick: float=1.5, on_progress: Optional[Callable]=None, more: Optional[Callable[[], List[int]]]=None, stop: Optional[Callable[[], bool]]=None) -> Dict:
    from ..db import connect
    done = {'filled': 0, 'other': 0, 'submitted_by_you': 0, 'errors': []}
    conn = connect(cfg.db_path)
    before = conn.execute("SELECT COUNT(*) FROM applications WHERE note LIKE 'submitted by you in the filled tab%'").fetchone()[0]

    def _item(x):
        return tuple(x) if isinstance(x, (tuple, list)) else (x, 'you')
    pending = [_item(x) for x in job_ids]
    n_done = 0

    def take_more():
        if more:
            for j in more() or []:
                j = _item(j)
                if all((j[0] != p[0] for p in pending)):
                    if j[1] == 'paste':
                        pending.insert(0, j)
                    else:
                        pending.append(j)
    try:
        with (session or (lambda: browser_session(cfg)))() as bctx:
            blank = bctx.pages[0] if bctx.pages else None
            watch = _Watch(conn)
            first_round = True
            while True:
                take_more()
                while pending:
                    if stop and stop():
                        pending.clear()
                        break
                    jid, trig = pending.pop(0)
                    watch.poll()
                    try:
                        r = run_form(conn, cfg, jid, actor='me', trigger=trig, keep_open=True, page_factory=bctx.new_page, defer=watch.add)
                        if trig == 'paste':
                            try:
                                watch.items[-1]['page'].bring_to_front()
                            except Exception:
                                pass
                        done['filled' if r.get('status') in ('filled', 'blocked', 'manual_step') else 'other'] += 1
                    except Exception as exc:
                        done['errors'].append(f'job {jid}: {str(exc)[:150]}')
                    n_done += 1
                    if on_progress:
                        on_progress(n_done, n_done + len(pending))
                    take_more()
                if first_round:
                    first_round = False
                    if blank is not None and (not blank.is_closed()) and (blank.url in ('about:blank', '')):
                        try:
                            blank.close()
                        except Exception:
                            pass
                    if watch.items:
                        try:
                            watch.items[0]['page'].bring_to_front()
                        except Exception:
                            pass
                deadline = time.time() + 60 * (minutes if minutes is not None else cfg.browser.batch_open_minutes)
                while watch.poll() and time.time() < deadline:
                    take_more()
                    if pending:
                        break
                    time.sleep(tick)
                take_more()
                if not pending:
                    break
            after = conn.execute("SELECT COUNT(*) FROM applications WHERE note LIKE 'submitted by you in the filled tab%'").fetchone()[0]
            done['submitted_by_you'] = after - before
    finally:
        conn.close()
    return done
