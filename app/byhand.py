from __future__ import annotations
import collections
import datetime as dt
import math
import re
import sqlite3
from typing import Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo
from . import audit
from .config import Config
from .db import utcnow
AGE_BANDS = (2, 5, 10)
BY_HAND_NOTE = 'applied by hand'
STATE_LABEL = {'applied': 'Applied', 'closed': 'Closed (no longer open)', 'dismissed': 'Not for me'}
SITE_NAME = {'linkedin': 'LinkedIn', 'naukri': 'Naukri', 'iimjobs': 'iimjobs', 'indeed': 'Indeed', 'internshala': 'Internshala', 'shine': 'Shine', 'instahyre': 'Instahyre', 'hirist': 'Hirist', 'foundit': 'foundit'}

def local_date(cfg: Config, now: Optional[dt.datetime]=None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.astimezone(ZoneInfo(cfg.timezone)).date().isoformat()

def _age_days(job: Dict, now: dt.datetime) -> float:
    first = job.get('posted_before') or job.get('created_at')
    return max(0.0, (now - dt.datetime.fromisoformat(first)).total_seconds() / 86400)

def _band(age_days: float) -> int:
    for i, limit in enumerate(AGE_BANDS):
        if age_days <= limit:
            return i
    return len(AGE_BANDS)

def _company_key(job: Dict) -> str:
    name = re.sub('[^a-z0-9]+', ' ', (job.get('company') or '').lower()).strip()
    return name or f'?{job['id']}'

def candidates(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None, exclude_ids: Iterable[int]=()) -> List[Dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    sites = list(cfg.manual_list.platforms)
    if not sites:
        return []
    rows = [dict(r) for r in conn.execute(f"SELECT j.* FROM jobs j WHERE j.platform IN ({','.join('?' * len(sites))}) AND j.fit_decision = 'apply' AND j.status = 'new' AND j.apply_email IS NULL AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.company_role = j.dedupe_key)", sites)]
    skip = set(exclude_ids)
    rows = [r for r in rows if r['id'] not in skip]
    for r in rows:
        r['age_days'] = _age_days(r, now)
    rows.sort(key=lambda r: (_band(r['age_days']), -(r['fit_score'] or 0), r['age_days'], r['id']))
    return rows

def choose(cands: List[Dict], n: int, max_per_company: int, max_per_family: int, taken_company: Optional[Dict[str, int]]=None, taken_family: Optional[Dict[str, int]]=None) -> List[Dict]:
    company = collections.Counter(taken_company or {})
    family = collections.Counter(taken_family or {})
    order = {job['id']: i for i, job in enumerate(cands)}
    chosen: Dict[int, Dict] = {}
    for use_family, use_company in ((True, True), (False, True), (False, False)):
        for job in cands:
            if len(chosen) >= n:
                break
            if job['id'] in chosen:
                continue
            ckey, fkey = (_company_key(job), job.get('role_family') or 'other')
            if use_company and company[ckey] >= max_per_company:
                continue
            if use_family and family[fkey] >= max_per_family:
                continue
            chosen[job['id']] = job
            company[ckey] += 1
            family[fkey] += 1
    return sorted(chosen.values(), key=lambda j: order[j['id']])

def _today_rows(conn: sqlite3.Connection, day: str) -> List[Dict]:
    return [dict(r) for r in conn.execute('SELECT p.id AS pick_id, p.state AS pick_state, p.position, p.acted_at, p.pick_date, j.* FROM manual_picks p JOIN jobs j ON j.id = p.job_id WHERE p.pick_date = ? ORDER BY p.position, p.id', (day,))]

def _add(conn: sqlite3.Connection, cfg: Config, day: str, n: int, now: Optional[dt.datetime], actor: str) -> int:
    have = _today_rows(conn, day)
    cands = candidates(conn, cfg, now, exclude_ids=[h['id'] for h in have])
    ml = cfg.manual_list
    family_cap = max(1, math.ceil((len(have) + n) * ml.max_family_share))
    picked = choose(cands, n, ml.max_per_company, family_cap, collections.Counter((_company_key(h) for h in have)), collections.Counter((h.get('role_family') or 'other' for h in have)))
    if not picked:
        return 0
    position = max((h['position'] for h in have), default=0)
    stamp = utcnow()
    with conn:
        for job in picked:
            position += 1
            conn.execute("INSERT OR IGNORE INTO manual_picks (job_id, pick_date, position, state, created_at) VALUES (?, ?, ?, 'todo', ?)", (job['id'], day, position, stamp))
        audit.log(conn, actor, 'byhand.pick', details={'date': day, 'added': len(picked), 'job_ids': [j['id'] for j in picked]})
    return len(picked)

def ensure_today(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None, actor: str='system') -> int:
    day = local_date(cfg, now)
    have = conn.execute('SELECT COUNT(*) FROM manual_picks WHERE pick_date = ?', (day,)).fetchone()[0]
    want = cfg.manual_list.per_day - have
    return _add(conn, cfg, day, want, now, actor) if want > 0 else 0

def add_more(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None, actor: str='me') -> int:
    return _add(conn, cfg, local_date(cfg, now), cfg.manual_list.more, now, actor)

def today_list(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> List[Dict]:
    return _today_rows(conn, local_date(cfg, now))

def progress(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> Dict:
    day = local_date(cfg, now)
    states = {r[0]: r[1] for r in conn.execute('SELECT state, COUNT(*) FROM manual_picks WHERE pick_date = ? GROUP BY 1', (day,))}
    total = sum(states.values())
    listed = [r[0] for r in conn.execute('SELECT job_id FROM manual_picks WHERE pick_date = ?', (day,))]
    return {'date': day, 'total': total, 'done': total - states.get('todo', 0), 'applied': states.get('applied', 0), 'per_day': cfg.manual_list.per_day, 'waiting': len(candidates(conn, cfg, now, exclude_ids=listed))}

def get_pick(conn: sqlite3.Connection, pick_id: int) -> Optional[Dict]:
    row = conn.execute('SELECT p.id AS pick_id, p.state AS pick_state, p.position, p.acted_at, p.pick_date, j.* FROM manual_picks p JOIN jobs j ON j.id = p.job_id WHERE p.id = ?', (pick_id,)).fetchone()
    return dict(row) if row else None

def mark(conn: sqlite3.Connection, cfg: Config, pick_id: int, action: str, actor: str='me') -> Dict:
    if action not in ('applied', 'closed', 'dismissed', 'undo'):
        raise ValueError(f"Unknown action '{action}'.")
    pick = get_pick(conn, pick_id)
    if pick is None:
        raise ValueError("That job isn't on a by-hand list.")
    job_id, now = (pick['id'], utcnow())
    sites = list(cfg.manual_list.platforms)
    if action == 'undo':
        if pick['pick_state'] == 'todo':
            return pick
        with conn:
            if pick['pick_state'] == 'applied':
                conn.execute(f'DELETE FROM applications WHERE job_id = ? AND note = ? AND method IN ({','.join('?' * len(sites))})', [job_id, BY_HAND_NOTE, *sites])
            left = conn.execute('SELECT COUNT(*) FROM applications WHERE job_id = ?', (job_id,)).fetchone()[0]
            if not left:
                conn.execute("UPDATE jobs SET status = 'new', updated_at = ? WHERE id = ? AND status IN ('applied', 'closed', 'dismissed')", (now, job_id))
            conn.execute("UPDATE manual_picks SET state = 'todo', acted_at = NULL WHERE id = ?", (pick_id,))
            audit.log(conn, actor, 'byhand.undo', 'job', job_id, {'was': pick['pick_state']})
        return get_pick(conn, pick_id)
    if pick['pick_state'] != 'todo':
        return pick
    with conn:
        if action == 'applied':
            existing = conn.execute('SELECT id FROM applications WHERE company_role = ?', (pick['dedupe_key'],)).fetchone()
            if existing is None:
                app_id = conn.execute("INSERT INTO applications (job_id, company_role, method, state, test_mode, sent_at, note, created_at, updated_at) VALUES (?, ?, ?, 'submitted', 0, ?, ?, ?, ?)", (job_id, pick['dedupe_key'], pick['platform'], now, BY_HAND_NOTE, now, now)).lastrowid
            else:
                app_id = existing['id']
            audit.log(conn, actor, 'application.by_hand', 'application', app_id, {'job_id': job_id, 'site': pick['platform'], 'role': pick['role_title'], 'company': pick['company']})
        else:
            audit.log(conn, actor, f'job.{action}', 'job', job_id, {'role': pick['role_title'], 'company': pick['company']})
        conn.execute('UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?', (action, now, job_id))
        conn.execute('UPDATE manual_picks SET state = ?, acted_at = ? WHERE id = ?', (action, now, pick_id))
    return get_pick(conn, pick_id)
_N = '(?<![\\d,.])(\\d+(?:\\.\\d+)?)'
_LAKH = '(?:lpa|lacs?|lakhs?|l\\.p\\.a\\.?)'
_SEP = '\\s*(?:-|–|—|to)\\s*'
_RANGE_LAKH = re.compile(f'{_N}\\s*(?:{_LAKH})?{_SEP}{_N}\\s*{_LAKH}', re.I)
_UPTO_LAKH = re.compile(f'(?:up\\s?to|max(?:imum)?(?: of)?)\\s*(?:₹|rs\\.?|inr)?\\s*{_N}\\s*{_LAKH}', re.I)
_ONE_LAKH = re.compile(f'{_N}\\s*{_LAKH}', re.I)
_RS = '(?:₹|rs\\.?|inr)?\\s*(\\d[\\d,]{3,})'
_RANGE_RS = re.compile(f'{_RS}{_SEP}{_RS}', re.I)
_ONE_RS = re.compile(_RS, re.I)
_MONTHLY = re.compile('month|/\\s*mo\\b|\\bp\\.?m\\b', re.I)
_YEARLY = re.compile('year|annum|\\bp\\.?a\\b|/\\s*yr|\\bctc\\b|annual', re.I)

def _fmt(x: float) -> str:
    return f'{x:.2f}'.rstrip('0').rstrip('.')

def pay_band(salary_text: Optional[str]) -> Optional[Tuple[Optional[float], float]]:
    text = (salary_text or '').replace('\xa0', ' ')
    if not text.strip():
        return None
    m = _RANGE_LAKH.search(text)
    if m:
        lo, hi = (float(m.group(1)), float(m.group(2)))
        return (lo, hi) if lo <= hi else None
    m = _RANGE_RS.search(text)
    if m:
        lo, hi = (float(g.replace(',', '')) for g in m.groups())
        monthly, yearly = (bool(_MONTHLY.search(text)), bool(_YEARLY.search(text)))
        if monthly and (not yearly):
            lo, hi = (lo * 12, hi * 12)
        elif not yearly and hi < 100000:
            return None
        return (lo / 100000.0, hi / 100000.0) if lo <= hi else None
    m = _UPTO_LAKH.search(text)
    if m:
        return (None, float(m.group(1)))
    m = _ONE_LAKH.search(text)
    if m:
        return (float(m.group(1)), float(m.group(1)))
    m = _ONE_RS.search(text)
    if m:
        v = float(m.group(1).replace(',', ''))
        if _MONTHLY.search(text) and (not _YEARLY.search(text)):
            v *= 12
        elif not _YEARLY.search(text) and v < 100000:
            return None
        return (v / 100000.0, v / 100000.0)
    return None

def expected_ctc(salary_text: Optional[str], default: float=8.0) -> Dict[str, str]:
    band = pay_band(salary_text)
    if band is None:
        why = 'no pay band in the post' if not (salary_text or '').strip() else f'no band I can read in “{salary_text}”'
        return {'number': _fmt(default), 'why': why}
    lo, hi = band
    if lo is None:
        if hi < default:
            return {'number': _fmt(hi), 'why': f'the post shows up to {_fmt(hi)} LPA, so not above it'}
        return {'number': _fmt(default), 'why': f'the post only shows an upper limit ({_fmt(hi)} LPA)'}
    if lo == hi:
        return {'number': _fmt(hi), 'why': f'the post shows {_fmt(hi)} LPA'}
    return {'number': _fmt((lo + hi) / 2), 'why': f'midpoint of the posted band ({_fmt(lo)}–{_fmt(hi)} LPA)'}

def default_expected(conn: sqlite3.Connection, fallback: float=8.0) -> float:
    row = conn.execute("SELECT answer FROM answers WHERE kind = 'standard' AND verified = 1 AND question = 'Expected CTC'").fetchone()
    m = re.search('otherwise\\s+(\\d+(?:\\.\\d+)?)', row['answer']) if row else None
    return float(m.group(1)) if m else fallback
QUICK = [('Phone', 'profile', 'Phone / WhatsApp'), ('Email', 'profile', 'Email for applications'), ('LinkedIn', 'profile', 'LinkedIn'), ('Current city', 'profile', 'Current city'), ('Experience', 'profile', 'Full-time experience'), ('Notice period', 'answer', 'Notice period'), ('Current CTC', 'answer', 'Current CTC'), ('Last drawn CTC', 'answer', 'Last drawn CTC'), ('Expected CTC', 'answer', 'Expected CTC'), ('Relocation', 'answer', 'Relocation')]
MORE_PROFILE = ['Name (as shown)', 'Legal first name', 'Legal last name', 'Date of birth', 'Gender', 'Nationality', 'Current address', 'Hometown', 'Including internship', 'Text fields']
_NOT_PASTEABLE = {'How did you hear about this role'}

def copy_chips(value: str) -> List[Dict[str, str]]:
    value = (value or '').strip()
    text = re.search('\\btext:\\s*"([^"]+)"', value)
    number = re.search('\\bnumber:\\s*(\\d+(?:\\.\\d+)?)\\s*(?:·|$)', value)
    if text or number:
        chips = [{'hint': 'number', 'text': number.group(1)}] if number else []
        return chips + ([{'hint': 'text', 'text': text.group(1)}] if text else [])
    url = re.search('https?://[^\\s)]+', value)
    if url:
        return [{'hint': '', 'text': url.group(0)}]
    main = re.sub('\\s*\\([^()]*\\)\\s*$', '', value).strip() or value
    if len(main) > 1 and main[0] in '"“' and (main[-1] in '"”'):
        main = main[1:-1].strip()
    chips = [{'hint': '', 'text': main, 'plain': '→' in main}]
    ten = re.search('\\((?:[^()]*?:\\s*)?(\\d{10})\\)', value)
    if ten:
        chips.append({'hint': '10 digits', 'text': ten.group(1)})
    lpa = re.match('^₹?\\s*(\\d+(?:\\.\\d+)?)\\s*LPA\\b', main)
    if lpa:
        chips.append({'hint': 'number', 'text': lpa.group(1)})
    return chips

def answers_panel(conn: sqlite3.Connection) -> Dict[str, List[Dict]]:
    profile = {r['item_key']: r['value'] for r in conn.execute('SELECT item_key, value FROM profile_items WHERE verified = 1 AND item_key IS NOT NULL ORDER BY position DESC')}
    standard = [dict(r) for r in conn.execute("SELECT question, answer, rule FROM answers WHERE kind = 'standard' AND verified = 1 ORDER BY position, id")]
    std = {r['question']: r['answer'] for r in standard}
    quick, used = ([], set())
    for label, table, key in QUICK:
        value = (profile if table == 'profile' else std).get(key)
        if not value:
            continue
        used.add(key)
        row = {'label': label, 'chips': copy_chips(value)}
        if key == 'Expected CTC':
            row['note'] = 'the number is shown on each job below'
        quick.append(row)
    more = [{'label': r['question'], 'chips': copy_chips(r['answer'])} for r in standard if r['question'] not in used and r['question'] not in _NOT_PASTEABLE]
    more += [{'label': k, 'chips': copy_chips(profile[k])} for k in MORE_PROFILE if profile.get(k)]
    bank = [dict(r) for r in conn.execute("SELECT question, answer, rule FROM answers WHERE kind = 'bank' AND verified = 1 ORDER BY position, id")]
    return {'quick': quick, 'more': more, 'bank': bank}
