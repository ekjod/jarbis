from __future__ import annotations
import datetime as dt
import json
import os
import threading
import time
import traceback
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
from . import audit
from .config import Config
from .db import connect, migrate, utcnow
NO_SCHEDULER_ENV = 'JOB_ASSISTANT_NO_SCHEDULER'
REPLY_RETRY_SECONDS = 20

def slots(day: dt.date, cfg: Config) -> List[dt.datetime]:
    tz = ZoneInfo(cfg.timezone)
    a, b = cfg.schedule.active_hours.split('-')
    start = dt.datetime.combine(day, dt.time.fromisoformat(a), tz)
    end = dt.datetime.combine(day, dt.time.fromisoformat(b), tz)
    out, t = ([], start)
    while t <= end:
        out.append(t)
        t += dt.timedelta(hours=cfg.schedule.gmail_scan_every_hours)
    return out

def latest_slot(now: dt.datetime, cfg: Config) -> Optional[dt.datetime]:
    now = now.astimezone(ZoneInfo(cfg.timezone))
    past = [s for s in slots(now.date(), cfg) if s <= now]
    return past[-1] if past else None

def next_slot(now: dt.datetime, cfg: Config) -> dt.datetime:
    now = now.astimezone(ZoneInfo(cfg.timezone))
    for day in (now.date(), now.date() + dt.timedelta(days=1)):
        for s in slots(day, cfg):
            if s > now:
                return s
    return slots(now.date() + dt.timedelta(days=1), cfg)[0]

def is_due(now: dt.datetime, last_run: Optional[dt.datetime], cfg: Config) -> bool:
    slot = latest_slot(now, cfg)
    return slot is not None and (last_run is None or last_run < slot)

def last_run(conn, job: str='gmail_scan') -> Optional[Dict]:
    row = conn.execute("SELECT * FROM scheduler_runs WHERE job = ? AND status != 'skipped' ORDER BY id DESC LIMIT 1", (job,)).fetchone()
    return dict(row) if row else None

def next_retry(now: dt.datetime, conn, cfg: Config) -> Optional[dt.datetime]:
    last = last_run(conn)
    if not last or last['trigger'] != 'schedule' or (not last.get('retryable')):
        return None
    slot = latest_slot(now, cfg)
    if slot is None:
        return None
    since = slot.astimezone(dt.timezone.utc).isoformat(timespec='seconds')
    attempts = conn.execute("SELECT COUNT(*) FROM scheduler_runs WHERE job = 'gmail_scan' AND trigger = 'schedule' AND status != 'skipped' AND started_at >= ?", (since,)).fetchone()[0]
    if attempts == 0 or attempts > cfg.schedule.retries:
        return None
    done = dt.datetime.fromisoformat(last['finished_at'] or last['started_at'])
    return done + dt.timedelta(minutes=cfg.schedule.retry_after_minutes)

def clear_stale(conn) -> int:
    with conn:
        return conn.execute("UPDATE scheduler_runs SET status = 'error', retryable = 1, finished_at = ?, summary = ? WHERE status = 'running'", (utcnow(), 'interrupted: the app was closed or the Mac slept before the run finished')).rowcount

@contextmanager
def _lock(cfg: Config):
    path = cfg.db_path.parent / '.run.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, 'w')
    try:
        _flock(fh, True)
    except OSError:
        fh.close()
        yield False
        return
    try:
        yield True
    finally:
        try:
            _flock(fh, False)
        finally:
            fh.close()

def _flock(fh, lock: bool) -> None:
    if os.name == 'nt':
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB if lock else fcntl.LOCK_UN)

def _log_line(cfg: Config, text: str) -> None:
    path = cfg.resolve('data/logs/auto.log')
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(ZoneInfo(cfg.timezone)).strftime('%Y-%m-%d %H:%M')
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(f'{stamp}  {text}\n')

def describe(s: Dict) -> str:
    parts = [f'{s.get('emails', 0)} alert emails', f'{s.get('new_jobs', 0)} new jobs']
    sc = s.get('scored') or {}
    if sc:
        parts.append(f'{sc.get('apply', 0)} to apply · {sc.get('review', 0)} review · {sc.get('skip', 0)} skipped')
    fw = s.get('forwards') or {}
    if fw.get('emails'):
        parts.append(f'{fw['emails']} forwarded post(s): {fw.get('saved', 0)} saved, {fw.get('drafted', 0)} drafted' + (f', {fw['needs_you']} to finish on Mail and forms' if fw.get('needs_you') else ''))
    d = s.get('drafts') or {}
    if d:
        parts.append(f'{d.get('drafted', 0)} email drafts')
    sf = s.get('sent_found') or {}
    if sf.get('marked'):
        parts.append(f'{len(sf['marked'])} sent by you from Gmail')
    r = s.get('replies') or {}
    if r:
        parts.append(f'{r.get('new', 0)} new replies')
    al = s.get('alerts') or {}
    if al.get('alerts') or al.get('drafts'):
        parts.append(f'{al.get('alerts', 0)} phone alert(s), {al.get('drafts', 0)} reply draft(s)')
    f = s.get('followups') or {}
    if f.get('drafted'):
        parts.append(f'{f['drafted']} follow-up drafts')
    for k in ('scoring_error', 'drafts_error', 'replies_error', 'forwards_error'):
        if s.get(k):
            parts.append(f'{k.split('_')[0]} problem: {s[k]}')
    for name, err in (s.get('account_errors') or {}).items():
        parts.append(f'{name} account not read: {err}')
    return ' · '.join(parts)

def gmail_extras(conn, cfg: Config, actor: str, client_factory: Optional[Callable]=None) -> Dict:
    from .followups import create_followups
    from .mail.imap_client import GmailError, GmailIMAP, has_credentials
    from .replies import scan_replies, tracked_applications
    from .sent_check import check_sent, pending
    out: Dict = {}
    if cfg.gmail is None or not (tracked_applications(conn) or pending(conn)):
        return out
    account = cfg.gmail.primary
    if not has_credentials(cfg.account_credentials(account)):
        return out
    from .mail.imap_client import GmailConnectionError
    factory = client_factory or (lambda c, acct: GmailIMAP(c, acct))
    for attempt in range(2):
        try:
            with factory(cfg, account) as client:
                out['sent_found'] = check_sent(conn, cfg, client, actor=actor)
                found: list = []
                out['replies'] = scan_replies(conn, cfg, client, actor=actor, found=found)
                if found:
                    from .alerts import handle as alert_replies
                    out['alerts'] = alert_replies(conn, cfg, client, found, actor=actor)
                out['followups'] = create_followups(conn, cfg, client, actor=actor)
            out.pop('replies_error', None)
            break
        except GmailConnectionError as exc:
            out['replies_error'] = str(exc)
            if attempt == 0:
                time.sleep(REPLY_RETRY_SECONDS)
        except GmailError as exc:
            out['replies_error'] = str(exc)
            break
    return out

def run_cycle(cfg: Config, trigger: str='schedule', scan: Optional[Callable]=None, extras: Optional[Callable]=None) -> Dict:
    from .discovery import scan_gmail
    from .mail.imap_client import GmailAuthError, GmailError
    if extras is None:
        extras = gmail_extras if scan is None else lambda conn, cfg, actor: {}
    scan = scan or scan_gmail
    retryable = 0
    actor = 'scheduler' if trigger == 'schedule' else 'me'
    with _lock(cfg) as got:
        conn = connect(cfg.db_path)
        try:
            migrate(conn)
            if not got:
                with conn:
                    conn.execute("INSERT INTO scheduler_runs (job, trigger, started_at, finished_at, status, summary) VALUES ('gmail_scan', ?, ?, ?, 'skipped', ?)", (trigger, utcnow(), utcnow(), 'another run was in progress'))
                return {'status': 'skipped', 'summary': 'another run was in progress'}
            clear_stale(conn)
            with conn:
                rid = conn.execute("INSERT INTO scheduler_runs (job, trigger, started_at, status) VALUES ('gmail_scan', ?, ?, 'running')", (trigger, utcnow())).lastrowid
            try:
                s = scan(conn, cfg, actor=actor)
                try:
                    s.update(extras(conn, cfg, actor))
                except Exception as exc:
                    s['replies_error'] = f'{type(exc).__name__}: {exc}'
                status, text = ('ok', describe(s))
                retryable = 1 if s.get('retry_soon') else 0
            except GmailAuthError as exc:
                status, text = ('error', f'Gmail: {exc}')
            except GmailError as exc:
                status, text, retryable = ('error', f'Gmail: {exc}', 1)
            except Exception as exc:
                status, text = ('error', f'{type(exc).__name__}: {exc}')
                _log_line(cfg, traceback.format_exc().replace('\n', ' | '))
            with conn:
                conn.execute('UPDATE scheduler_runs SET finished_at = ?, status = ?, summary = ?, retryable = ? WHERE id = ?', (utcnow(), status, text, retryable, rid))
                audit.log(conn, actor, 'scheduler.run', 'scheduler_run', rid, {'job': 'gmail_scan', 'trigger': trigger, 'status': status, 'summary': text})
            _log_line(cfg, f'[{trigger}] {status}: {text}')
            return {'status': status, 'summary': text}
        finally:
            conn.close()

class Scheduler:

    def __init__(self, cfg: Config, tick_seconds: int=60, run: Callable=run_cycle):
        self.cfg, self.tick, self.run = (cfg, tick_seconds, run)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def wanted(cfg: Config) -> bool:
        return cfg.schedule.enabled and (not os.environ.get(NO_SCHEDULER_ENV))

    def start(self) -> None:
        with _lock(self.cfg) as got:
            if got:
                conn = connect(self.cfg.db_path)
                try:
                    migrate(conn)
                    clear_stale(conn)
                finally:
                    conn.close()
        self._thread = threading.Thread(target=self._loop, name='job-assistant-scheduler', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check_once(self, now: Optional[dt.datetime]=None) -> bool:
        now = now or dt.datetime.now(dt.timezone.utc)
        conn = connect(self.cfg.db_path)
        try:
            migrate(conn)
            last = last_run(conn)
            retry_at = next_retry(now, conn, self.cfg)
        finally:
            conn.close()
        last_at = dt.datetime.fromisoformat(last['started_at']) if last else None
        ran = False
        if is_due(now, last_at, self.cfg) or (retry_at is not None and retry_at <= now):
            self.run(self.cfg, 'schedule')
            ran = True
        self.check_summary(now)
        self.check_careers(now)
        self.check_websearch(now)
        self.check_engine(now)
        self.check_auto_open(now)
        self.check_ai_catchup(now)
        self.check_linkedin(now)
        self.check_updates(now)
        return ran

    def check_updates(self, now: Optional[dt.datetime]=None) -> bool:
        from . import updater as U
        conn = connect(self.cfg.db_path)
        try:
            if not U.due(conn, self.cfg, now):
                return False
        finally:
            conn.close()

        def work():
            c = connect(self.cfg.db_path)
            try:
                U.check(c, self.cfg)
            finally:
                c.close()
        threading.Thread(target=work, name='job-assistant-update-check', daemon=True).start()
        return True

    def check_linkedin(self, now: Optional[dt.datetime]=None) -> bool:
        from . import linkedin_auto as L
        if L._running.locked():
            return False
        conn = connect(self.cfg.db_path)
        try:
            migrate(conn)
            is_due = L.due(conn, self.cfg, now)
        finally:
            conn.close()
        if is_due:

            def work():
                r = L.run(self.cfg, trigger='schedule')
                if r.get('status') not in ('busy', 'off'):
                    _log_line(self.cfg, f'[linkedin] {r.get('status')}: {r.get('text') or ''}')
            threading.Thread(target=work, name='job-assistant-linkedin', daemon=True).start()
        return is_due
    _last_catchup: Optional[dt.datetime] = None

    def check_ai_catchup(self, now: Optional[dt.datetime]=None) -> bool:
        if not self.cfg.ai.catch_up:
            return False
        now = now or dt.datetime.now(dt.timezone.utc)
        every = dt.timedelta(minutes=self.cfg.ai.plan_catchup_minutes)
        if self._last_catchup and now - self._last_catchup < every:
            return False
        if any((t.is_alive() and t.name == 'job-assistant-aicheck' for t in threading.enumerate())):
            return False
        self._last_catchup = now
        from .scoring import catch_up

        def work():
            conn = connect(self.cfg.db_path)
            try:
                migrate(conn)
                r = catch_up(conn, self.cfg)
            finally:
                conn.close()
            if r.get('skipped'):
                return
            _log_line(self.cfg, f'[claude check] {r.get('claude_checked', 0)} jobs checked by Claude')
        threading.Thread(target=work, name='job-assistant-aicheck', daemon=True).start()
        return True
    forms = None

    def check_auto_open(self, now: Optional[dt.datetime]=None) -> int:
        b = self.cfg.browser
        if not self.forms or not b.auto_open or (not b.auto_open_count) or (not b.auto_open_times):
            return 0
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(self.cfg.timezone)
        now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
        slots = [dt.datetime.combine(now.date(), dt.time.fromisoformat(t), tz) for t in b.auto_open_times]
        slots = [s for s in slots if s <= now < s + dt.timedelta(hours=b.auto_open_window_hours)]
        if not slots:
            return 0
        slot = max(slots).isoformat(timespec='minutes')
        conn = connect(self.cfg.db_path)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = 'auto_open.last'").fetchone()
            if row and row[0] >= slot:
                return 0
            cur = getattr(self.forms, 'current', None)
            if cur and cur.get('batch_you') is not None:
                return 0
            from .engine import for_you_queue
            ids = for_you_queue(conn, self.cfg)[:b.auto_open_count]
            with conn:
                conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('auto_open.last', ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at", (slot, now.isoformat(timespec='seconds')))
        finally:
            conn.close()
        if ids:
            self.forms.add_batch(ids)
        _log_line(self.cfg, f'[auto-open] {slot}: opened {len(ids)} form(s) in tabs for you to submit')
        return len(ids)
    _last_engine: Optional[dt.datetime] = None

    def check_engine(self, now: Optional[dt.datetime]=None) -> bool:
        if self.cfg.mode != 'auto':
            return False
        now = now or dt.datetime.now(dt.timezone.utc)
        if self._last_engine and now - self._last_engine < dt.timedelta(minutes=30):
            return False
        self._last_engine = now
        from .engine import run_engine

        def work():
            r = run_engine(self.cfg, actor='scheduler')
            if r.get('skipped'):
                return
            _log_line(self.cfg, '[engine] ' + ' · '.join((f'{k} {v}' for k, v in r.items() if k != 'items' and v)))
        threading.Thread(target=work, name='job-assistant-engine', daemon=True).start()
        return True

    def check_careers(self, now: Optional[dt.datetime]=None) -> bool:
        from .careers.run import _running, careers_due, run_careers
        if _running.locked():
            return False
        conn = connect(self.cfg.db_path)
        try:
            migrate(conn)
            due = careers_due(conn, self.cfg, now)
        finally:
            conn.close()
        if due:

            def work():
                r = run_careers(self.cfg, trigger='schedule')
                _log_line(self.cfg, f'[careers] {r.get('status')}: {r.get('text') or r.get('summary')}')
            threading.Thread(target=work, name='job-assistant-careers', daemon=True).start()
        return due

    def check_websearch(self, now: Optional[dt.datetime]=None) -> bool:
        from . import websearch as W
        if self.cfg.search.provider == 'none' or W._running.locked():
            return False
        conn = connect(self.cfg.db_path)
        try:
            migrate(conn)
            is_due = W.due(conn, self.cfg, now)
        finally:
            conn.close()
        if is_due:

            def work():
                r = W.run(self.cfg, trigger='schedule')
                _log_line(self.cfg, f'[websearch] {r.get('status')}: {r.get('text') or ''}')
            threading.Thread(target=work, name='job-assistant-websearch', daemon=True).start()
        return is_due

    def check_summary(self, now: Optional[dt.datetime]=None) -> bool:
        from .summary import send_summary, summary_due
        conn = connect(self.cfg.db_path)
        try:
            if not summary_due(conn, self.cfg, now):
                return False
            r = send_summary(conn, self.cfg, trigger='schedule')
            _log_line(self.cfg, f'[summary] {r['status']}: to {r['to']}' + (f' ({r['error']})' if r['error'] else ''))
            return True
        finally:
            conn.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception:
                _log_line(self.cfg, 'scheduler check failed: ' + traceback.format_exc().replace('\n', ' | '))
            try:
                if restart_wanted(self.cfg) and idle():
                    restart_for_update(self.cfg)
            except Exception:
                _log_line(self.cfg, 'restart check failed: ' + traceback.format_exc().replace('\n', ' | '))
            self._stop.wait(self.tick)
PROCESS_STARTED = time.time()
RESTART_CODE = 75

def restart_flag(cfg: Config):
    return cfg.db_path.parent / 'restart-requested'

def restart_wanted(cfg: Config) -> bool:
    f = restart_flag(cfg)
    return f.exists() and f.stat().st_mtime > PROCESS_STARTED - 5

def idle() -> bool:
    busy = {'job-assistant-engine', 'job-assistant-careers', 'job-assistant-forms', 'job-assistant-run', 'job-assistant-websearch', 'job-assistant-aicheck', 'job-assistant-scan', 'job-assistant-linkedin'}
    if any((t.is_alive() and t.name in busy for t in threading.enumerate())):
        return False
    try:
        from .forms.runner import _busy
        if _busy.locked():
            return False
    except Exception:
        pass
    return True

def restart_for_update(cfg: Config) -> None:
    try:
        restart_flag(cfg).unlink()
    except OSError:
        pass
    _log_line(cfg, '[update] new files from the review: restarting to load them')
    os._exit(RESTART_CODE)
