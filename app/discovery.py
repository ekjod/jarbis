from __future__ import annotations
import datetime as dt
import json
import re
import sqlite3
from typing import Callable, Dict, List, Optional
from . import audit
from .config import Config
from .db import utcnow
from .links import freshness_lower_bound, gmail_web_link, has_sensitive_params, is_action_link
from .mail.imap_client import GmailAuthError, GmailConnectionError, GmailError, GmailIMAP, gmail_query, has_credentials
from .mail.message import AlertEmail, parse_email
from .mail.parsers import JobCard, parse_alert
_CITY_SPLIT = re.compile('[,(·|/]')

def _norm(s: Optional[str]) -> str:
    s = (s or '').lower()
    s = re.sub('\\b(pvt|private|ltd|limited|llp|inc|india|technologies|technology|solutions)\\b\\.?', ' ', s)
    return re.sub('[^a-z0-9]+', ' ', s).strip()

def _city(location: Optional[str]) -> str:
    if not location:
        return ''
    return _norm(_CITY_SPLIT.split(location)[0])

def dedupe_key(card: JobCard) -> str:
    company, title, city = (_norm(card.company), _norm(card.title), _city(card.location))
    if company and title:
        return f'{company}|{title}|{city}'
    if card.platform_job_id:
        return f'{card.site}:{card.platform_job_id}'
    return f'url:{card.url}'

def _record_email(conn, email: AlertEmail, site: str, status: str, jobs_found: int, note: Optional[str], account: str='main') -> int:
    cur = conn.execute('INSERT INTO alert_emails (gmail_msgid, message_id, site, sender, subject, received_at, status, jobs_found, note, labelled, processed_at, account) VALUES (?,?,?,?,?,?,?,?,?,0,?,?)', (email.gmail_msgid, email.message_id, site, email.sender, email.subject, email.date.isoformat(timespec='seconds'), status, jobs_found, note, utcnow(), account))
    return int(cur.lastrowid)

def store_cards(conn: sqlite3.Connection, cards: List[JobCard], email: AlertEmail, alert_email_id: int, posted_after: Optional[dt.datetime]) -> Dict[str, int]:
    new = merged = 0
    now = utcnow()
    seen = email.date.isoformat(timespec='seconds')
    for c in cards:
        if not c.url:
            continue
        if has_sensitive_params(c.url) or is_action_link(c.url):
            continue
        key = dedupe_key(c)
        row = conn.execute('SELECT id FROM jobs WHERE dedupe_key = ?', (key,)).fetchone()
        if row is None:
            cur = conn.execute("INSERT INTO jobs (dedupe_key, platform, platform_job_id, company, role_title, location, work_mode, experience_text, experience_min, experience_max, salary_text, source_url, apply_method, apply_email, jd_text, jd_status, posted_after, posted_before, last_seen_at, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',?,?)", (key, c.site, c.platform_job_id, c.company, c.title, c.location, c.work_mode, c.experience_text, c.experience_min, c.experience_max, c.salary_text, c.url, 'email' if c.apply_email else 'naukri' if c.site == 'naukri' else 'linkedin' if c.site == 'linkedin' else 'unknown', c.apply_email, c.jd_text, c.jd_status or ('from_email' if c.jd_text else 'not_available'), posted_after.isoformat(timespec='seconds') if posted_after else None, seen, seen, now, now))
            job_id = int(cur.lastrowid)
            new += 1
        else:
            job_id = int(row['id'])
            merged += 1
            conn.execute('UPDATE jobs SET last_seen_at = ? WHERE id = ? AND (last_seen_at IS NULL OR last_seen_at < ?)', (seen, job_id, seen))
            conn.execute("UPDATE jobs SET scored_at = NULL WHERE id = ? AND status = 'expired' AND last_seen_at = ?", (job_id, seen))
        conn.execute('INSERT OR IGNORE INTO job_sources (job_id, source, source_url, alert_email_id, evidence, seen_at) VALUES (?,?,?,?,?,?)', (job_id, f'{c.site}_alert', c.url, alert_email_id, c.evidence, now))
    return {'new': new, 'merged': merged}

def process_email(conn: sqlite3.Connection, cfg: Config, email: AlertEmail, account: str='main') -> Dict:
    prev = conn.execute('SELECT id, status FROM alert_emails WHERE gmail_msgid = ?', (email.gmail_msgid,)).fetchone()
    if prev is not None:
        if prev['status'] != 'unknown_format':
            return {'status': 'already_processed', 'new': 0, 'merged': 0}
        with conn:
            conn.execute('DELETE FROM alert_emails WHERE id = ?', (prev['id'],))
    site = cfg.gmail.site_for_sender(email.sender) if cfg.gmail else None
    if site is None:
        with conn:
            _record_email(conn, email, 'unknown', 'unknown_format', 0, f'sender {email.sender} not in alert_senders', account)
        return {'status': 'unknown_format', 'new': 0, 'merged': 0}
    result = parse_alert(site, email)
    if result.status == 'unknown_format':
        from . import ai_assist as AIA
        if AIA.usable(conn, cfg, 'alert_emails'):
            got = AIA.read_alert(conn, cfg, email, site)
            if got is not None:
                result = got
    if any((not c.url for c in result.cards)):
        address = next((a.address for a in cfg.gmail.accounts if a.name == account), None) if cfg.gmail else None
        email_link = gmail_web_link(email.gmail_msgid, address)
        for c in result.cards:
            if not c.url:
                c.url = email_link or ''
    lower = None
    for u in result.see_all_urls:
        lower = freshness_lower_bound(u, email.date)
        if lower:
            break
    with conn:
        eid = _record_email(conn, email, site, result.status, len(result.cards), result.note, account)
        counts = store_cards(conn, result.cards, email, eid, lower) if result.cards else {'new': 0, 'merged': 0}
    return {'status': result.status, 'site': site, **counts}

def forget_email(conn: sqlite3.Connection, gmail_msgid: str) -> int:
    row = conn.execute('SELECT id FROM alert_emails WHERE gmail_msgid = ?', (gmail_msgid,)).fetchone()
    if row is None:
        return 0
    eid = row['id']
    job_ids = [r[0] for r in conn.execute('SELECT job_id FROM job_sources WHERE alert_email_id = ?', (eid,))]
    conn.execute('DELETE FROM job_sources WHERE alert_email_id = ?', (eid,))
    deleted = 0
    for jid in job_ids:
        others = conn.execute('SELECT COUNT(*) FROM job_sources WHERE job_id = ?', (jid,)).fetchone()[0]
        if others == 0:
            deleted += conn.execute("DELETE FROM jobs WHERE id = ? AND status = 'new'", (jid,)).rowcount
    conn.execute('DELETE FROM alert_emails WHERE id = ?', (eid,))
    return deleted

def scan_gmail(conn: sqlite3.Connection, cfg: Config, *, days: Optional[int]=None, dry_run: bool=False, actor: str='me', client_factory: Optional[Callable]=None, redo_site: Optional[str]=None) -> Dict:
    g = cfg.gmail
    days = days or g.lookback_days
    factory = client_factory or (lambda c, acct: GmailIMAP(c, acct))
    summary: Dict = {'emails': 0, 'parsed': 0, 'unknown_format': 0, 'no_jobs': 0, 'already_processed': 0, 'new_jobs': 0, 'merged_jobs': 0, 'labelled': 0, 'by_site': {}, 'by_account': {}, 'skipped_accounts': [], 'account_errors': {}, 'dry_run': dry_run}
    if redo_site is not None and redo_site not in g.alert_senders:
        raise GmailError(f"Unknown site '{redo_site}'. Known: {', '.join(g.alert_senders)}")
    query = gmail_query(g.alert_senders[redo_site], days, None) if redo_site else gmail_query(g.all_sender_terms(), days, g.processed_label)
    summary['redo_site'] = redo_site
    summary['jobs_replaced'] = 0
    errors: List[Exception] = []
    ok = 0
    for account in g.accounts:
        if not has_credentials(cfg.account_credentials(account)):
            summary['skipped_accounts'].append(account.name)
            continue
        try:
            acct = _scan_account(conn, cfg, factory(cfg, account), account.name, query, dry_run, summary, redo=bool(redo_site))
        except (GmailAuthError, GmailError) as exc:
            errors.append(exc)
            summary['account_errors'][account.name] = str(exc)
            if isinstance(exc, GmailConnectionError):
                summary['retry_soon'] = True
            continue
        summary['by_account'][account.name] = acct
        ok += 1
        if not redo_site:
            from .forwards import scan_forwards
            try:
                with factory(cfg, account) as fclient:
                    fw = scan_forwards(conn, cfg, fclient, account=account.name, days=days, actor=actor, dry_run=dry_run, client_factory=client_factory)
                tot = summary.setdefault('forwards', {'emails': 0, 'saved': 0, 'drafted': 0, 'duplicate': 0, 'needs_you': 0, 'empty': 0, 'items': []})
                for k, v in fw.items():
                    tot[k] = tot[k] + v if k in tot else v
            except (GmailAuthError, GmailError) as exc:
                summary['forwards_error'] = f'{account.name}: {exc}'
    if ok == 0:
        if errors:
            raise errors[0]
        raise GmailAuthError('No Gmail credentials found. Add the app password to secrets/gmail.env.')
    if not dry_run:
        with conn:
            audit.log(conn, actor, 'gmail.scan', details=summary)
        from .scoring import RulesError, score_jobs
        try:
            summary['scored'] = score_jobs(conn, cfg, only_unscored=True, actor=actor)
        except RulesError as exc:
            summary['scoring_error'] = str(exc)
        from .emails import EmailRulesError, create_email_drafts
        try:
            d = create_email_drafts(conn, cfg, actor=actor, client_factory=client_factory)
            summary['drafts'] = {k: d[k] for k in ('eligible', 'drafted', 'blocked', 'skipped_cap')}
        except (EmailRulesError, GmailAuthError, GmailError) as exc:
            summary['drafts_error'] = str(exc)
    return summary

def _scan_account(conn, cfg: Config, client: GmailIMAP, name: str, query: str, dry_run: bool, summary: Dict, redo: bool=False) -> Dict:
    g = cfg.gmail
    acct = {'emails': 0, 'new_jobs': 0, 'labelled': 0}

    def bump(site: str, jobs: int) -> None:
        summary['by_site'].setdefault(site, {'emails': 0, 'jobs': 0})
        summary['by_site'][site]['emails'] += 1
        summary['by_site'][site]['jobs'] += jobs
    with client:
        uids = client.search(query)[-g.max_messages_per_scan:]
        acct['emails'] = len(uids)
        summary['emails'] += len(uids)
        to_label: List[str] = []
        labelled_ids: List[str] = []
        for uid, msgid, raw in client.fetch(uids):
            email = parse_email(raw, gmail_msgid=msgid, uid=uid)
            if dry_run:
                site = g.site_for_sender(email.sender) or 'unknown'
                res = parse_alert(site, email) if site != 'unknown' else None
                st = res.status if res else 'unknown_format'
                summary[st] = summary.get(st, 0) + 1
                bump(site, len(res.cards) if res else 0)
                continue
            if redo:
                with conn:
                    summary['jobs_replaced'] += forget_email(conn, email.gmail_msgid)
            out = process_email(conn, cfg, email, account=name)
            st = out['status']
            summary[st] = summary.get(st, 0) + 1
            summary['new_jobs'] += out.get('new', 0)
            summary['merged_jobs'] += out.get('merged', 0)
            acct['new_jobs'] += out.get('new', 0)
            bump(out.get('site', 'unknown'), out.get('new', 0) + out.get('merged', 0))
            if st in ('parsed', 'no_jobs', 'already_processed'):
                to_label.append(uid)
                labelled_ids.append(msgid)
        if to_label and (not dry_run):
            client.ensure_label(g.processed_label)
            client.add_label(to_label, g.processed_label)
            acct['labelled'] = len(to_label)
            summary['labelled'] += len(to_label)
            with conn:
                conn.executemany('UPDATE alert_emails SET labelled = 1 WHERE gmail_msgid = ?', [(m,) for m in labelled_ids])
    return acct

def age_window(posted_after: Optional[str], posted_before: Optional[str], now: Optional[dt.datetime]=None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)

    def hours(iso: Optional[str]) -> Optional[int]:
        if not iso:
            return None
        return max(0, int((now - dt.datetime.fromisoformat(iso)).total_seconds() // 3600))
    hi, lo = (hours(posted_after), hours(posted_before))
    if hi is not None and lo is not None:
        return f'{lo}–{hi}h'
    if lo is not None:
        return f'{lo}h+'
    return 'unknown'
