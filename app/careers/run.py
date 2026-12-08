from __future__ import annotations
import datetime as dt
import json
import sqlite3
import threading
import traceback
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
from .. import audit
from ..config import Config
from ..db import connect, migrate, utcnow
from ..discovery import dedupe_key
from ..mail.parsers import JobCard
from ..scoring import load_rules, score_job, score_jobs
from .companies import detect
from .feeds import READERS, Posting
from .http import Blocked, FeedError, NotFound, PoliteClient
METHOD = {'greenhouse': 'greenhouse', 'lever': 'lever', 'ashby': 'other_ats', 'workday': 'workday', 'html': 'company_site'}
PLATFORM = {'html': 'company'}
_running = threading.Lock()

def make_client(cfg: Config) -> PoliteClient:
    return PoliteClient(cfg.db_path.parent / 'cache' / 'careers', per_host_seconds=cfg.careers.per_host_seconds, cache_hours=cfg.careers.cache_hours)

def location_ok(location: str, rules, cfg: Config) -> bool:
    import re
    from ..scoring import is_foreign
    if not location or not is_foreign(location, rules):
        return True
    return any((re.search(p, location, re.I) for p in cfg.careers.keep_locations_abroad))

def keeper(rules) -> Callable[[str], bool]:

    def keep(title: str, location: str='', jd: str='') -> bool:
        res = score_job({'role_title': title, 'company': 'x', 'location': location, 'jd_text': jd, 'created_at': utcnow()}, rules)
        return bool(res.get('family')) and (not res.get('dealbreaker'))
    return keep

def _save_posting(conn: sqlite3.Connection, company: Dict, p: Posting, ats: str, now: str) -> (int, bool):
    platform = PLATFORM.get(ats, ats)
    card = JobCard(site=platform, title=p.title, url=p.url, platform_job_id=p.ats_id, company=company['name'], location=p.location or None)
    key = dedupe_key(card)
    row = conn.execute('SELECT id, status FROM jobs WHERE dedupe_key = ?', (key,)).fetchone()
    mode = 'remote' if p.remote else None
    if row:
        conn.execute("UPDATE jobs SET last_seen_at = ?, company_id = COALESCE(company_id, ?), jd_text = COALESCE(jd_text, NULLIF(?, '')), jd_status = CASE WHEN jd_text IS NULL AND ? != '' THEN 'from_feed' ELSE jd_status END, apply_url = CASE WHEN ? THEN ? ELSE COALESCE(apply_url, ?) END, scored_at = CASE WHEN status = 'expired' THEN NULL ELSE scored_at END, taken_down_at = NULL, updated_at = ? WHERE id = ?", (now, company['id'], p.jd_text, p.jd_text, ats == 'greenhouse' and bool(p.apply_url), p.apply_url, p.apply_url, now, row['id']))
        job_id, new = (row['id'], False)
    else:
        job_id = conn.execute("INSERT INTO jobs (dedupe_key, platform, platform_job_id, company, role_title, location, work_mode, salary_text, source_url, apply_method, apply_url, jd_text, jd_status, posted_after, posted_before, status, last_seen_at, company_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',?,?,?,?)", (key, platform, p.ats_id, company['name'], p.title, p.location or None, mode, p.salary_text or None, p.url, METHOD.get(ats, 'company_site'), p.apply_url, p.jd_text or None, 'from_feed' if p.jd_text else 'not_available', p.posted, p.posted or now, now, company['id'], now, now)).lastrowid
        new = True
    conn.execute('INSERT OR IGNORE INTO job_sources (job_id, source, source_url, alert_email_id, evidence, seen_at) VALUES (?, ?, ?, NULL, ?, ?)', (job_id, f'{ats}_feed', p.url, f'{company['name']} careers feed: {p.title} · {p.location}'[:300], now))
    return (job_id, new)

def check_company(conn: sqlite3.Connection, cfg: Config, client: PoliteClient, company: Dict, rules, actor: str='scheduler') -> Dict:
    ats = company['ats']
    out = {'company': company['name'], 'ats': ats, 'seen': 0, 'kept': 0, 'new': 0, 'expired': 0, 'error': None}
    keep = keeper(rules)
    reader = READERS.get(ats)
    now = utcnow()
    if reader is None:
        return out
    try:
        posts = reader(client, board=company.get('board') or '', careers_url=company.get('careers_url') or '', searches=cfg.careers.workday_searches, keep=lambda t: keep(t), max_details=cfg.careers.max_details_per_company)
    except (NotFound, Blocked, FeedError) as exc:
        status = 'blocked' if isinstance(exc, Blocked) else 'no_feed' if isinstance(exc, NotFound) else 'error'
        out['error'] = f'{type(exc).__name__}: {exc}'
        with conn:
            conn.execute('UPDATE companies SET status = ?, last_checked_at = ?, last_error = ?, updated_at = ? WHERE id = ?', (status, now, out['error'][:300], now, company['id']))
        return out
    in_family = [p for p in posts if p.title and keep(p.title, p.location, p.jd_text[:3000])]
    kept = [p for p in in_family if location_ok(p.location, rules, cfg)]
    out['seen'], out['kept'], out['elsewhere'] = (len(posts), len(kept), len(in_family) - len(kept))
    with conn:
        live = set()
        for p in kept:
            job_id, new = _save_posting(conn, company, p, ats, now)
            live.add(job_id)
            out['new'] += new
        if ats != 'html' or posts:
            gone = [r['id'] for r in conn.execute("SELECT id FROM jobs WHERE company_id = ? AND status = 'new' AND platform = ?", (company['id'], PLATFORM.get(ats, ats))) if r['id'] not in live]
            elsewhere = {dedupe_key(JobCard(site=PLATFORM.get(ats, ats), title=p.title, url=p.url, platform_job_id=p.ats_id, company=company['name'], location=p.location or None)) for p in in_family if p not in kept}
            for jid in gone:
                key = conn.execute('SELECT dedupe_key FROM jobs WHERE id = ?', (jid,)).fetchone()[0]
                why = 'not kept: outside the career-page locations (careers.keep_locations)' if key in elsewhere else "expired: no longer on the company's careers feed"
                conn.execute("UPDATE jobs SET status = 'expired', expired_at = ?, taken_down_at = ?, fit_reasons = ?, updated_at = ? WHERE id = ?", (now, now, json.dumps([why]), now, jid))
            out['expired'] = len(gone)
        conn.execute("UPDATE companies SET status = 'ok', last_checked_at = ?, last_ok_at = ?, last_error = NULL, jobs_seen = ?, jobs_kept = ?, updated_at = ? WHERE id = ?", (now, now, len(posts), len(kept), now, company['id']))
    return out

def _detect_some(conn: sqlite3.Connection, cfg: Config, client: PoliteClient, limit: int, actor: str, progress: Optional[Callable]=None) -> Dict:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=cfg.careers.redetect_days)).isoformat()
    rows = [dict(r) for r in conn.execute("SELECT * FROM companies WHERE enabled = 1 AND ats IN ('unknown', 'none') AND (detect_tried_at IS NULL OR detect_tried_at < ?) ORDER BY source = 'profile' DESC, detect_tried_at, name LIMIT ?", (cutoff, limit))]
    out = {'tried': 0, 'found': 0, 'items': []}
    for c in rows:
        found = None
        try:
            found = detect(client, c)
        except Exception as exc:
            found = None
            out['items'].append({'company': c['name'], 'error': str(exc)[:200]})
        now = utcnow()
        with conn:
            if found:
                ats, board, url, how = found
                conn.execute("UPDATE companies SET ats = ?, board = ?, careers_url = COALESCE(?, careers_url), detected_by = ?, status = 'unchecked', detect_tried_at = ?, updated_at = ? WHERE id = ?", (ats, board or None, url, how, now, now, c['id']))
                audit.log(conn, actor, 'company.feed_found', 'company', c['id'], {'ats': ats, 'board': board, 'how': how})
                out['found'] += 1
                out['items'].append({'company': c['name'], 'ats': ats, 'board': board, 'how': how})
            else:
                conn.execute("UPDATE companies SET ats = CASE WHEN careers_url IS NOT NULL THEN 'html' ELSE 'none' END, detect_tried_at = ?, status = CASE WHEN careers_url IS NOT NULL THEN 'unchecked' ELSE 'no_feed' END, updated_at = ? WHERE id = ?", (now, now, c['id']))
        out['tried'] += 1
        if progress:
            progress(out)
    return out

def run_careers(cfg: Config, *, trigger: str='schedule', detect_limit: Optional[int]=None, company_ids: Optional[List[int]]=None, client: Optional[PoliteClient]=None, progress: Optional[Callable]=None) -> Dict:
    if not _running.acquire(blocking=False):
        return {'status': 'skipped', 'summary': 'a careers check is already running'}
    actor = 'scheduler' if trigger == 'schedule' else 'me'
    conn = connect(cfg.db_path)
    try:
        migrate(conn)
        with conn:
            rid = conn.execute("INSERT INTO feed_runs (kind, trigger, started_at) VALUES ('check', ?, ?)", (trigger, utcnow())).lastrowid
        client = client or make_client(cfg)
        summary: Dict = {'companies': 0, 'seen': 0, 'kept': 0, 'new': 0, 'expired': 0, 'errors': 0, 'found': 0, 'tried': 0, 'items': []}
        try:
            if company_ids is None:
                d = _detect_some(conn, cfg, client, cfg.careers.detect_per_run if detect_limit is None else detect_limit, actor, progress)
                summary['tried'], summary['found'] = (d['tried'], d['found'])
            rules = load_rules(cfg)
            sql = "SELECT * FROM companies WHERE enabled = 1 AND ats IN ('greenhouse', 'lever', 'ashby', 'workday', 'html')"
            args: list = []
            if company_ids:
                sql += f' AND id IN ({','.join('?' * len(company_ids))})'
                args = list(company_ids)
            for c in [dict(r) for r in conn.execute(sql + ' ORDER BY name', args)]:
                r = check_company(conn, cfg, client, c, rules, actor)
                summary['companies'] += 1
                for k in ('seen', 'kept', 'new', 'expired'):
                    summary[k] += r[k]
                summary['errors'] += bool(r['error'])
                summary['items'].append(r)
                if progress:
                    progress(summary)
            sc = score_jobs(conn, cfg, only_unscored=True, actor=actor)
            summary['scored'] = sc
            status = 'ok'
        except Exception as exc:
            status = 'error'
            summary['error'] = f'{type(exc).__name__}: {exc}'
            from ..scheduler import _log_line
            _log_line(cfg, 'careers check failed: ' + traceback.format_exc().replace('\n', ' | '))
        text = describe(summary)
        with conn:
            conn.execute('UPDATE feed_runs SET finished_at = ?, status = ?, summary = ? WHERE id = ?', (utcnow(), status, json.dumps({**summary, 'text': text}, ensure_ascii=False)[:200000], rid))
            audit.log(conn, actor, 'careers.check', 'feed_run', rid, {'status': status, 'summary': text})
        summary['status'], summary['text'], summary['requests'] = (status, text, client.requests)
        return summary
    finally:
        conn.close()
        _running.release()

def describe(s: Dict) -> str:
    parts = [f'{s.get('companies', 0)} companies checked', f'{s.get('kept', 0)} postings in your role families and places', f'{s.get('new', 0)} new jobs']
    if s.get('expired'):
        parts.append(f'{s['expired']} taken down')
    if s.get('tried'):
        parts.append(f'feeds looked up for {s['tried']} companies, {s.get('found', 0)} found')
    if s.get('errors'):
        parts.append(f"{s['errors']} couldn't be read")
    if s.get('error'):
        parts.append(f'problem: {s['error']}')
    return ' · '.join(parts)

def last_check(conn: sqlite3.Connection) -> Optional[Dict]:
    r = conn.execute("SELECT * FROM feed_runs WHERE kind = 'check' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None

def careers_due(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> bool:
    if not cfg.careers.enabled:
        return False
    tz = ZoneInfo(cfg.timezone)
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    past = [dt.datetime.combine(now.date(), dt.time.fromisoformat(t), tz) for t in cfg.careers.check_times]
    past = [p for p in past if p <= now]
    if not past:
        return False
    slot = max(past).astimezone(dt.timezone.utc).isoformat(timespec='seconds')
    return conn.execute("SELECT 1 FROM feed_runs WHERE kind = 'check' AND started_at >= ?", (slot,)).fetchone() is None
