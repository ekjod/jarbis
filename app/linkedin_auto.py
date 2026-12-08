from __future__ import annotations
import datetime as dt
import json
import re
import sqlite3
import threading
import time
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
from . import audit
from .config import Config
from .db import connect, migrate, utcnow
ON_KEY = 'linkedin.auto'
PAUSE_KEY = 'linkedin.auto_needs_you'
NEXT_KEY = 'linkedin.next_search'
LOGIN_URL = 'https://www.linkedin.com/login'
BLOCKED_URL = re.compile('linkedin\\.com/(login|uas/|checkpoint|authwall|signup|m/login)|/challenge', re.I)
BLOCKED_TEXT = re.compile("quick security check|security verification|verify (that )?you(’|')?re (a )?human|unusual activity|let(’|')?s do a quick|sign in to (view|see) more|join linkedin|you(’|')?ve reached the (weekly |commercial )?(search )?limit", re.I)
CAPTCHA_JS = '() => !!document.querySelector(\'iframe[src*="captcha"], iframe[title*="captcha" i], #captcha-internal, [id*="captcha" i], iframe[src*="arkoselabs"], iframe[src*="funcaptcha"]\')'
_running = threading.Lock()

def _get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    try:
        row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None

def _put(conn: sqlite3.Connection, key: str, value: Optional[str]) -> None:
    with conn:
        if value is None:
            conn.execute('DELETE FROM settings WHERE key = ?', (key,))
        else:
            conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (key, value, utcnow()))

def is_on(conn: sqlite3.Connection, cfg: Config) -> bool:
    v = _get(conn, ON_KEY)
    return cfg.linkedin.auto if v is None else v == 'on'

def set_on(conn: sqlite3.Connection, on: bool, actor: str='me') -> None:
    _put(conn, ON_KEY, 'on' if on else 'off')
    if on:
        _put(conn, PAUSE_KEY, None)
    with conn:
        audit.log(conn, actor, 'settings.linkedin_auto', details={'on': on})

def needs_you(conn: sqlite3.Connection) -> Optional[str]:
    return _get(conn, PAUSE_KEY)

def clear_needs_you(conn: sqlite3.Connection, actor: str='me') -> None:
    _put(conn, PAUSE_KEY, None)
    with conn:
        audit.log(conn, actor, 'linkedin.auto_resumed')

def _stop_for_you(conn: sqlite3.Connection, reason: str) -> None:
    _put(conn, PAUSE_KEY, reason)

def _tz(cfg: Config):
    try:
        return ZoneInfo(cfg.timezone)
    except Exception:
        return dt.timezone.utc

def slots(cfg: Config, day: dt.date) -> List[dt.datetime]:
    out = []
    for t in cfg.linkedin.times:
        try:
            h, m = (int(x) for x in t.split(':'))
            out.append(dt.datetime(day.year, day.month, day.day, h, m, tzinfo=_tz(cfg)))
        except ValueError:
            continue
    return sorted(out)

def last(conn: sqlite3.Connection) -> Optional[Dict]:
    row = conn.execute("SELECT ts, details FROM audit_log WHERE action = 'linkedin.auto_run' ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    try:
        d = json.loads(row['details'] or '{}')
    except ValueError:
        d = {}
    return {'ts': row['ts'], **d}

def due(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> bool:
    if not is_on(conn, cfg) or needs_you(conn):
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    local = now.astimezone(_tz(cfg))
    passed = [s for s in slots(cfg, local.date()) if s <= local]
    if not passed:
        return False
    lr = last(conn)
    if not lr:
        return True
    return dt.datetime.fromisoformat(lr['ts']) < passed[-1]

def next_time(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> Optional[str]:
    if not is_on(conn, cfg) or needs_you(conn):
        return None
    local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(_tz(cfg))
    for day in (local.date(), local.date() + dt.timedelta(days=1)):
        for s in slots(cfg, day):
            if s > local:
                return ('today ' if day == local.date() else 'tomorrow ') + s.strftime('%H:%M')
    return None

def todays_searches(conn: sqlite3.Connection, cfg: Config) -> List[Dict[str, str]]:
    from .postscan import linkedin_searches
    allq = linkedin_searches(cfg, cfg.linkedin.posted)
    try:
        start = int(_get(conn, NEXT_KEY) or 0) % len(allq)
    except ValueError:
        start = 0
    n = min(cfg.linkedin.searches_per_run, len(allq))
    _put(conn, NEXT_KEY, str((start + n) % len(allq)))
    return [allq[(start + i) % len(allq)] for i in range(n)]

def blocked(page) -> Optional[str]:
    url = page.url or ''
    if BLOCKED_URL.search(url):
        return 'LinkedIn asked you to sign in' if re.search('login|authwall|signup|uas/', url, re.I) else 'LinkedIn showed a security check'
    try:
        if page.evaluate(CAPTCHA_JS):
            return 'LinkedIn showed a CAPTCHA'
        head = page.evaluate('() => document.querySelector(\'[data-urn*="urn:li:activity"], .feed-shared-update-v2\')\n          ? \'\' : (document.body ? document.body.innerText : \'\').slice(0, 3000)')
    except Exception:
        return None
    m = BLOCKED_TEXT.search(head or '')
    if not m:
        return None
    t = m.group(0).lower()
    if 'limit' in t:
        return 'LinkedIn says your search limit is reached'
    if 'sign in' in t or 'join linkedin' in t:
        return 'LinkedIn asked you to sign in'
    return 'LinkedIn showed a security check'

def run(cfg: Config, trigger: str='schedule', *, session: Optional[Callable]=None, sleep: Callable[[float], None]=time.sleep, client_factory=None) -> Dict:
    from . import postscan
    from .forms.runner import FormError, _busy, browser_session
    if not _running.acquire(blocking=False):
        return {'status': 'busy', 'text': 'already reading LinkedIn'}
    actor = 'me' if trigger == 'me' else 'scheduler'
    conn = connect(cfg.db_path)
    out: Dict = {'status': '', 'trigger': trigger, 'searches': [], 'pages': []}
    logged = False
    try:
        migrate(conn)
        if trigger != 'me' and (not is_on(conn, cfg)):
            return {'status': 'off', 'text': 'automatic LinkedIn reading is off'}
        if needs_you(conn):
            return {'status': 'needs_you', 'text': needs_you(conn)}
        if not _busy.acquire(blocking=False):
            return {'status': 'busy', 'text': "Jarbis's browser is busy with a form; tried again in a minute"}
        logged = True
        searches = todays_searches(conn, cfg)
        try:
            with (session or (lambda: browser_session(cfg)))() as bctx:
                page = bctx.pages[0] if bctx.pages else bctx.new_page()
                for i, s in enumerate(searches):
                    if i:
                        sleep(cfg.linkedin.between_searches_seconds)
                    page.goto(s['url'], wait_until='domcontentloaded')
                    sleep(4)
                    why = blocked(page)
                    if why:
                        _stop_for_you(conn, why)
                        out.update(status='needs_you', text=why, at=s['label'])
                        break
                    got = page.evaluate(postscan.SCAN_JS, {'scrolls': cfg.linkedin.scrolls, 'pause': cfg.linkedin.scroll_pause_ms})
                    why = blocked(page)
                    if why:
                        _stop_for_you(conn, why)
                        out.update(status='needs_you', text=why, at=s['label'])
                        break
                    got = got or {'posts': [], 'total': 0}
                    out['searches'].append({'label': s['label'], 'total': got.get('total', 0), 'with_email': len(got.get('posts') or [])})
                    out['pages'].append({'url': s['url'], 'total': got.get('total', 0), 'posts': got.get('posts') or []})
        except FormError as exc:
            out.update(status='error', text=str(exc))
        finally:
            _busy.release()
        results: List[Dict] = []
        for pg in out.pop('pages'):
            r = postscan.start(cfg, pg, kind='linkedin_auto', actor=actor, client_factory=client_factory, wait=True)
            st = postscan.status(r['scan_id']) or {}
            results += st.get('results') or []
        c = postscan.summary(results)
        out['counts'] = c
        if not out['status']:
            out['status'] = 'done'
            read = sum((x['total'] for x in out['searches']))
            out['text'] = f'{len(out['searches'])} search(es), {read} post(s) read, {sum((x['with_email'] for x in out['searches']))} with an email: {c.get('drafted', 0)} drafted'
        return out
    except Exception as exc:
        out.update(status='error', text=f'{type(exc).__name__}: {exc}'[:300])
        out.pop('pages', None)
        return out
    finally:
        try:
            if logged:
                with conn:
                    audit.log(conn, actor, 'linkedin.auto_run', details={k: v for k, v in out.items() if k != 'pages'})
        finally:
            conn.close()
            _running.release()

def open_sign_in(cfg: Config) -> None:
    from .forms.runner import open_browser
    open_browser(cfg, LOGIN_URL, allow_never=True)
