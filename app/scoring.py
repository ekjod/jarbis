from __future__ import annotations
import datetime as dt
import json
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import yaml
from . import audit
from .config import Config
from .db import utcnow

class RulesError(Exception):
    pass

def _rx(pattern: str) -> re.Pattern:
    return re.compile('(?<![a-z0-9])(?:' + pattern + ')(?![a-z0-9])', re.I)

@dataclass
class Rules:
    raw: Dict
    families: List[Tuple[str, Dict, List[re.Pattern]]] = field(default_factory=list)
    skills: List[Tuple[str, re.Pattern]] = field(default_factory=list)
    locations: List[Tuple[int, str, re.Pattern]] = field(default_factory=list)
    dealbreakers: Dict[str, Dict] = field(default_factory=dict)
    review: Dict[str, Dict] = field(default_factory=dict)

    @property
    def w(self) -> Dict[str, int]:
        return self.raw['weights']

def load_rules(cfg: Config) -> Rules:
    path = Path(cfg.fit_rules)
    if not path.is_file():
        raise RulesError(f'{path} is missing')
    try:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        r = Rules(raw=raw)
        if sum(raw['weights'].values()) != 100:
            raise RulesError('weights in fit_rules.yaml must add up to 100')
        for name, fam in raw['families'].items():
            r.families.append((name, fam, [_rx(p) for p in fam['titles']]))
        r.skills = [(label, _rx(p)) for label, p in raw['skills'].items()]
        r.locations = [(int(x['points']), x['label'], _rx(x['pattern'])) for x in raw['locations']]
        for sec in ('dealbreakers', 'review'):
            compiled = {}
            for key, rule in (raw.get(sec) or {}).items():
                compiled[key] = {'reason': rule['reason'], **{k: _rx(v) for k, v in rule.items() if k != 'reason'}}
            setattr(r, sec, compiled)
    except (KeyError, TypeError, re.error, yaml.YAMLError) as exc:
        raise RulesError(f'fit_rules.yaml has a problem: {exc}') from exc
    return r

def _snippet(text: str, m: re.Match, width: int=35) -> str:
    a, b = (max(0, m.start() - width), min(len(text), m.end() + width))
    s = re.sub('\\s+', ' ', text[a:b]).strip()
    return ('…' if a else '') + s + ('…' if b < len(text) else '')

def _check(rule: Dict, title: str, company: str, location: str, jd: str) -> Optional[str]:
    fields = {'title': title, 'company': company, 'location': location, 'jd': jd, 'any': ' \n'.join([title, company, jd])}
    for key, rx in rule.items():
        if key == 'reason':
            continue
        m = rx.search(fields.get(key, '') or '')
        if m:
            return f"{key}: '{_snippet(fields[key], m, 20)}'"
    return None
_REMOTE_WORDS = re.compile('\\b(remote|work from home|wfh|anywhere|hybrid|on-?site|flexible|multiple locations?|various|global|worldwide|headquarters|hq)\\b', re.I)

def is_foreign(location: str, rules: 'Rules') -> bool:
    if not location:
        return False
    for pts, label, rx in rules.locations:
        if not label.startswith(('outside', 'remote')) and rx.search(location):
            return False
    rest = re.sub('[^a-z]+', ' ', _REMOTE_WORDS.sub(' ', location.lower())).strip()
    return len(rest) >= 3
_YEARS = re.compile('(?<![\\d.])(\\d{1,2})(?:\\.\\d)?\\s*(?:\\+|plus)?\\s*(?:(?:-|–|to)\\s*\\d{1,2}\\s*\\+?\\s*)?(?:years?|yrs?)\\b(?=[^.\\n]{0,40}\\b(?:experience|exp)\\b)|\\b(?:experience|exp)\\b[^.\\n\\d]{0,25}(?<![\\d.])(\\d{1,2})\\s*(?:\\+|plus)?\\s*(?:(?:-|–|to)\\s*\\d{1,2}\\s*)?(?:years?|yrs?)\\b', re.I)
_YEARS_MORE = re.compile('\\b(?:experience|exp)\\b\\s*(?:required|needed)?\\s*[:\\-–]\\s*(?:\\n\\s*)?(?:of\\s*)?(\\d{1,2})\\s*(?:\\+|plus)?\\s*(?:(?:-|–|to)\\s*\\d{1,2}\\s*)?(?:years?|yrs?)\\b|\\b(?:minimum|min\\.?|at\\s*least|atleast)\\s*(?:of\\s*)?(\\d{1,2})\\s*\\+?\\s*(?:years?|yrs?)\\b|(?<![\\d.])(\\d{1,2})\\s*\\+\\s*(?:years?|yrs?)\\b|(?<![\\d.])(\\d{1,2})\\s*(?:years?|yrs?)\\s*(?:in\\s*)?total\\b', re.I)

def min_years_asked(jd: str) -> Optional[float]:
    found = [int(m.group(1) or m.group(2)) for m in _YEARS.finditer(jd or '')]
    found += [int(next((g for g in m.groups() if g))) for m in _YEARS_MORE.finditer(jd or '')]
    found = [n for n in found if n <= 25]
    return min(found) if found else None

def score_job(job: Dict, rules: Rules, now: Optional[dt.datetime]=None, max_age_days: int=30) -> Dict:
    title = job.get('role_title') or ''
    company = job.get('company') or ''
    location = job.get('location') or ''
    jd = job.get('jd_text') or ''
    w = rules.w
    out = {'score': 0, 'decision': 'skip', 'family': None, 'cv': 'general', 'reasons': [], 'breakdown': []}
    seen = job.get('last_seen_at') or job.get('posted_before') or job.get('created_at')
    now = now or dt.datetime.now(dt.timezone.utc)
    if seen and (now - dt.datetime.fromisoformat(seen)).days > max_age_days:
        out['reasons'].append(f'expired: last seen in an alert more than {max_age_days} days ago')
        out['expired'] = True
        return out
    sales_eng = rules.review.get('sales_engineer')
    is_sales_eng = bool(sales_eng and _check(sales_eng, title, company, location, jd))
    for key, rule in rules.dealbreakers.items():
        if key == 'engineering' and is_sales_eng:
            continue
        hit = _check(rule, title, company, location, jd)
        if hit:
            out['reasons'].append(f'{rule['reason']} ({hit})')
            out['breakdown'].append({'part': 'deal-breaker', 'points': 0, 'max': 100, 'evidence': f'{hit} ↔ PROFILE.md Never apply: {rule['reason']}'})
            out['dealbreaker'] = key
            return out
    t_points, family, t_evidence = (0, None, 'no target role-family word in the title')
    generic = rules.raw['generic_family']
    for name, fam, patterns in rules.families:
        m = next((p.search(title) for p in patterns if p.search(title)), None)
        if m:
            family = name
            pts = w['title'] if name != generic else int(rules.raw['generic_title_points'])
            t_points = pts
            t_evidence = f"Title '{title}' ('{m.group(0)}') ↔ Profile role family: {fam['label']}"
            out['cv'] = fam.get('cv', 'general')
            break
    out['family'] = family
    out['breakdown'].append({'part': 'title', 'points': t_points, 'max': w['title'], 'evidence': t_evidence})
    est = rules.raw['skills_estimate_from_title']
    estimate = est['family'] if family and family != generic else est['generic'] if family else est['none']
    estimate = round(estimate * w['skills'] / 45)
    if jd.strip():
        matched = []
        for label, rx in rules.skills:
            m = rx.search(jd)
            if m:
                matched.append(f"JD: '{_snippet(jd, m)}' ↔ Profile skill: {label}")
        need = int(rules.raw['skills_for_full_points'])
        s_points = round(w['skills'] * min(len(matched), need) / need)
        note = '' if job.get('jd_status') != 'preview' else ' (from a job description preview)'
        evidence = matched or [f'none of the profile skills appear in the job description{note}']
        if job.get('jd_status') == 'preview' and s_points < estimate:
            s_points = estimate
            evidence = evidence + [f'preview only: estimated from title ({estimate})']
        out['breakdown'].append({'part': 'skills', 'points': s_points, 'max': w['skills'], 'evidence': '; '.join(evidence[:6])})
    else:
        s_points = estimate
        out['breakdown'].append({'part': 'skills', 'points': s_points, 'max': w['skills'], 'evidence': 'estimated from title (no job description in the alert)'})
    l_points, l_evidence = (int(rules.raw['unknown_location_points']), 'location not given')
    foreign = rules.raw.get('foreign_if_not_india', False) and is_foreign(location, rules)
    if location:
        best = None
        for pts, label, rx in rules.locations:
            m = rx.search(location)
            if m and (best is None or pts > best[0]):
                best = (pts, label, m.group(0))
        if foreign:
            out_pts = next((pts for pts, label, _rx in rules.locations if label.startswith('outside')), 12)
            best = (out_pts, 'outside India (no Indian city or state in it)', location)
        if best:
            l_points = round(best[0] * w['location'] / 15)
            l_evidence = f"Location '{location}' ↔ Profile: {best[1]}"
        else:
            l_evidence = f"Location '{location}' not recognised"
    out['breakdown'].append({'part': 'location', 'points': l_points, 'max': w['location'], 'evidence': l_evidence})
    out['score'] = min(100, t_points + s_points + l_points)
    th = rules.raw['thresholds']
    if out['score'] >= th['apply']:
        out['decision'] = 'apply'
    elif out['score'] >= th['review']:
        out['decision'] = 'review'
        out['reasons'].append(f'fit {out['score']} is in the review band ({th['review']}–{th['apply'] - 1})')
    else:
        out['decision'] = 'skip'
        out['reasons'].append(f'fit {out['score']} is below {th['review']}')
    if out['decision'] != 'skip':
        for key, rule in rules.review.items():
            hit = _check(rule, title, company, location, jd)
            if key == 'outside_india' and (not hit) and foreign:
                hit = f"location: '{location}'"
            if hit:
                out['reasons'].append(f'{rule['reason']} ({hit})')
                out['decision'] = 'review'
        need = rules.raw.get('review_if_min_years_at_least')
        yrs = min_years_asked(title + '\n' + jd) if need else None
        if yrs is not None and yrs >= need:
            out['reasons'].append(f'asks for {yrs:g}+ years of experience (you have 13 months)')
            out['decision'] = 'review'
    return out

def score_jobs(conn: sqlite3.Connection, cfg: Config, *, only_unscored: bool=False, unchecked: bool=False, actor: str='system', now: Optional[dt.datetime]=None) -> Dict[str, int]:
    rules = load_rules(cfg)
    sql = "SELECT * FROM jobs WHERE status IN ('new', 'expired') AND taken_down_at IS NULL"
    args: list = []
    if only_unscored:
        sql += ' AND scored_at IS NULL'
    if unchecked:
        sql += unchecked_sql()
        args.append(_cutoff(cfg, now))
    counts = {'scored': 0, 'apply': 0, 'review': 0, 'skip': 0, 'expired': 0}
    stamp = utcnow()
    rows = [dict(r) for r in conn.execute(sql, args)]
    results = {job['id']: score_job(job, rules, now=now, max_age_days=cfg.max_job_age_days) for job in rows}
    from . import ai_assist as AIA
    use_scoring, use_cv = (AIA.usable(conn, cfg, 'scoring'), AIA.usable(conn, cfg, 'cv_choice'))
    if use_scoring or use_cv:
        ask_for = []
        for job in rows:
            res = results[job['id']]
            if res['decision'] in ('apply', 'review') and (not res.get('expired')):
                ask_for.append({**job, '_rule_score': res['score'], '_rule_decision': res['decision'], '_rule_reasons': res['reasons']})
        ask_for.sort(key=lambda j: -(j['_rule_score'] or 0))
        verdicts = AIA.review_jobs(conn, cfg, ask_for)
        for jid, v in verdicts.items():
            results[jid] = AIA.merge_verdict(results[jid], v, scoring=use_scoring, cv_choice=use_cv)
        counts['claude_checked'] = len(verdicts)
    with conn:
        for job in rows:
            res = results[job['id']]
            expired = bool(res.get('expired'))
            conn.execute('UPDATE jobs SET role_family = ?, cv_label = ?, fit_score = ?, fit_decision = ?, fit_reasons = ?, fit_breakdown = ?, scored_at = ?, status = ?, expired_at = ?, updated_at = ? WHERE id = ?', (res['family'], res['cv'], res['score'], res['decision'], json.dumps(res['reasons']), json.dumps(res['breakdown']), stamp, 'expired' if expired else 'new', job.get('expired_at') or stamp if expired else None, stamp, job['id']))
            counts['scored'] += 1
            counts['expired' if expired else res['decision']] += 1
        if counts['scored']:
            audit.log(conn, actor, 'jobs.score', details={**counts, 'only_unscored': only_unscored, **({'unchecked': True} if unchecked else {})})
    return counts

def unchecked_sql() -> str:
    return " AND status = 'new' AND fit_decision IN ('apply', 'review') AND ai_verdict IS NULL AND created_at >= ?"

def _cutoff(cfg: Config, now: Optional[dt.datetime]=None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now - dt.timedelta(days=cfg.max_job_age_days)).isoformat(timespec='seconds')

def unchecked_count(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> int:
    sql = 'SELECT COUNT(*) FROM jobs WHERE taken_down_at IS NULL' + unchecked_sql()
    return conn.execute(sql, (_cutoff(cfg, now),)).fetchone()[0]
_catching_up = threading.Lock()

def catch_up(conn: sqlite3.Connection, cfg: Config, actor: str='scheduler') -> Dict[str, int]:
    from . import ai_assist as AIA
    from . import claude_plan
    if not cfg.ai.catch_up:
        return {'skipped': 'catch-up is off'}
    if not (AIA.usable(conn, cfg, 'scoring') or AIA.usable(conn, cfg, 'cv_choice')):
        return {'skipped': 'Claude scoring is off'}
    if claude_plan.paused_until(conn) and 'plan' in (AIA.route(conn, cfg, 'scoring'), AIA.route(conn, cfg, 'cv_choice')):
        return {'skipped': 'Claude plan is resting'}
    if not unchecked_count(conn, cfg):
        return {'skipped': 'nothing to check'}
    if not _catching_up.acquire(blocking=False):
        return {'skipped': 'already running'}
    try:
        return score_jobs(conn, cfg, unchecked=True, actor=actor)
    finally:
        _catching_up.release()
