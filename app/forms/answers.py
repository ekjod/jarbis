from __future__ import annotations
import datetime as dt
import difflib
import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional
import yaml
from ..config import Config
CHOICE_KINDS = {'radio', 'checkbox', 'select', 'dropdown', 'gdropdown', 'combobox', 'check'}
TEXT_KINDS = {'text', 'textarea', 'email', 'tel', 'url', 'number', 'date', 'gdate', 'time'}
STOP = {'the', 'a', 'an', 'of', 'to', 'your', 'you', 'do', 'are', 'is', 'in', 'for', 'and', 'or', 'please', 'what', 'have', 'with', 'this', 'that', 'on', 'at', 'be', 'if', 'any', 'we', 'us', 'our', 'how', 'will', 'would', 'can', 'did', 'does', 'there', 'it', 'as', 'by', 'from', 'i', 'me', 'my', 'mention', 'enter', 'select', 'provide', 'share', 'kindly'}

class RulesError(Exception):
    pass

def norm(text: str) -> str:
    t = (text or '').lower().replace('’', "'")
    t = re.sub('\\*|\\(required\\)|required', ' ', t)
    t = re.sub("[^a-z0-9+%#?'/ ]+", ' ', t)
    t = t.replace('/', ' ')
    return re.sub('\\s+', ' ', t).strip(' ?')

def tokens(text: str) -> set:
    return {w for w in re.findall('[a-z0-9+%#]+', norm(text)) if w not in STOP}

def similarity(a: str, b: str) -> float:
    ta, tb = (tokens(a), tokens(b))
    jac = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
    return max(jac, difflib.SequenceMatcher(None, norm(a), norm(b)).ratio() if min(len(a), len(b)) < 60 else 0)

@dataclass
class Field:
    id: str
    label: str
    kind: str
    required: bool = False
    options: List[str] = field(default_factory=list)
    hint: str = ''
    searchable: bool = False
    name: str = ''

    @property
    def is_choice(self) -> bool:
        return self.kind in CHOICE_KINDS

@dataclass
class Decision:
    action: str
    value: object = None
    source: str = ''
    note: str = ''
    hurdle: Optional[str] = None
    draft: str = ''

@dataclass
class Context:
    job: Dict
    cv_path: Optional[str] = None
    today: dt.date = field(default_factory=dt.date.today)
    fill_drafts: bool = False

def load_form_rules(cfg: Config) -> Dict:
    path = cfg.form_rules
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RulesError(f'{path.name}: {exc}') from exc
    rules = data.get('rules') or []
    for r in rules:
        for key in ('match', 'not', 'name'):
            if r.get(key):
                try:
                    r[f'_{key}'] = re.compile(r[key])
                except re.error as exc:
                    raise RulesError(f'{path.name}: rule {r.get('id')}: bad {key} regex: {exc}') from exc
        r['_choose'] = [re.compile(p, re.I) for p in r.get('choose') or []]
    return data

def _bank(conn: sqlite3.Connection) -> List[Dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM answers WHERE kind = 'bank' AND verified = 1 ORDER BY id")]

def pick_options(options: List[str], patterns: List[re.Pattern]) -> Optional[str]:
    for p in patterns:
        for o in options:
            if p.search(norm(o)) or p.search(o.strip().lower()):
                return o
    return None

def option_for_text(options: List[str], answer: str) -> Optional[str]:
    a = norm(answer)
    for o in options:
        if norm(o) == a:
            return o
    first = re.match('^(yes|no)\\b', a)
    if first:
        hits = [o for o in options if re.match(f'^{first.group(1)}\\b', norm(o))]
        if len(hits) == 1:
            return hits[0]
    hits = [o for o in options if norm(o) and (a.startswith(norm(o) + ' ') or norm(o).startswith(a + ' '))]
    return hits[0] if len(hits) == 1 else None

def _years_range(option: str):
    o = norm(option).replace('yrs', 'years').replace('year', 'years').replace('yearss', 'years')
    if re.search('fresher|no experience|^0$|^none', o):
        return (0, 0)
    if 'month' in o:
        m = re.findall('\\d+(?:\\.\\d+)?', o)
        if len(m) >= 2:
            return (float(m[0]) / 12, float(m[1]) / 12)
        if m and re.search('less|under|below|upto|up to', o):
            return (0, float(m[0]) / 12)
        return None
    m = re.findall('\\d+(?:\\.\\d+)?', o)
    if re.search('less than|under|below|< ?\\d|up ?to|upto', o) and m:
        return (0, float(m[0]))
    if len(m) >= 2:
        return (float(m[0]), float(m[1]))
    if m and re.search('\\+|more than|above|over|or more', o):
        return (float(m[0]), 99)
    if m:
        return (float(m[0]), float(m[0]))
    return None

def _experience_option(options: List[str], years: float=13 / 12) -> Optional[str]:
    best = None
    for o in options:
        r = _years_range(o)
        if r and r[0] <= years <= r[1] + (0.999 if r[0] == r[1] and r[0] >= 1 else 0):
            width = r[1] - r[0]
            if best is None or width < best[0]:
                best = (width, o)
    return best[1] if best else None

def _band_midpoint_lpa(salary_text: str) -> Optional[float]:
    s = (salary_text or '').lower().replace(',', '')
    nums = [float(x) for x in re.findall('\\d+(?:\\.\\d+)?', s)]
    if not nums:
        return None
    if any((n >= 10000 for n in nums)):
        nums = [n / 100000 for n in nums]
    elif not re.search('lpa|lakh|lac|\\bl\\b|lpa', s):
        return None
    if len(nums) >= 2:
        return round((nums[0] + nums[1]) / 2, 1)
    return round(nums[0], 1)

def _person(data: Dict):
    cfg = data.get('_cfg')
    return cfg.person if cfg is not None else None

def _family_specialisation(job: Dict, f: Field, spec) -> str:
    fam = (job.get('role_family') or '').lower()
    if f.kind == 'checkbox' or not spec.parts:
        return spec.full
    return next((p for p in spec.parts if p.lower() == fam), spec.parts[0])

def _computed(name: str, f: Field, rule: Dict, ctx: Context, data: Dict) -> Decision:
    job = ctx.job
    rid = rule.get('id', '')
    if name.startswith('@score:'):
        level = name.split(':', 1)[1]
        lab = norm(f.label)
        if level == 'mba' and re.search('percent|%', lab) and (not re.search('cgpa|gpa', lab)):
            return Decision('hurdle', hurdle='manual_step', source=rid, note=f'The form wants the MBA score as a percentage ("{f.label}"). The CGPA is never converted: fill it yourself or skip the job.')
        return Decision('fill', str(data['scores'][level]), rid)
    person = _person(data)
    if name == '@sponsorship':
        from ..scoring import is_foreign, load_rules
        try:
            if job.get('location') and data.get('_cfg') is not None:
                data.setdefault('_fit', load_rules(data['_cfg']))
                abroad = is_foreign(job['location'], data['_fit'])
            else:
                abroad = False
        except Exception:
            abroad = False
        if f.kind in TEXT_KINDS:
            if abroad and (not (person and person.sponsorship_abroad)):
                return Decision('unknown', source=rid)
            return Decision('fill', person.sponsorship_abroad if abroad else 'No', rid)
        o = pick_options(f.options, [re.compile('^yes\\b')] if abroad else [re.compile('^no\\b')])
        return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
    if name == '@age':
        b = person.birth_date if person else None
        if b is None:
            return Decision('unknown', source=rid, note='no date of birth in person.yaml')
        t = ctx.today
        return Decision('fill', str(t.year - b.year - ((t.month, t.day) < (b.month, b.day))), rid)
    if name == '@cv':
        if not ctx.cv_path:
            return Decision('hurdle', hurdle='manual_step', source=rid, note="No CV file is uploaded yet (CVs page), so the resume field can't be filled.")
        return Decision('fill', ctx.cv_path, rid)
    if name == '@expected_ctc':
        mid = _band_midpoint_lpa(job.get('salary_text') or '')
        dflt = person.expected_ctc_default if person else 0
        if mid is None and (not dflt):
            return Decision('unknown', source=rid, note='no expected CTC in person.yaml and no band in the post')
        if f.kind == 'number' or (f.is_choice is False and re.search('lpa|lakh|in numbers|numeric', norm(f.label + ' ' + f.hint))):
            if mid is None:
                return Decision('fill', f'{dflt:g}', rid, note=f'expected CTC {dflt:g} LPA (no band in the post)')
            return Decision('fill', f'{mid:g}', rid, note=f'midpoint of the posted band ({job.get('salary_text')})')
        if f.is_choice:
            target = mid if mid is not None else dflt
            for o in f.options:
                r = _years_range(o.replace('lpa', '').replace('LPA', '').replace('lakh', '').replace('Lakh', ''))
                if r and r[0] <= target <= r[1]:
                    return Decision('fill', o, rid)
            return Decision('unknown', source=rid)
        return Decision('fill', 'Open to discussion, as per company norms for the role.', rid)
    if name == '@experience':
        months = person.experience_months if person else None
        if months is None:
            return Decision('unknown', source=rid, note='no experience in person.yaml')
        if f.is_choice:
            o = _experience_option(f.options, months / 12)
            return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
        if f.kind == 'number' or re.search('in years|numeric|number', norm(f.label + ' ' + f.hint)):
            return Decision('fill', f'{months / 12:.2f}', rid, note=f'{months} months = {months / 12:.2f} years')
        return Decision('fill', person.experience_text or f'{months} months', rid)
    if name == '@heard_about':
        p = (job.get('platform') or '').lower()
        names = {'linkedin': 'LinkedIn', 'naukri': 'Naukri', 'iimjobs': 'iimjobs', 'indeed': 'Indeed', 'internshala': 'Internshala', 'instahyre': 'Instahyre', 'hirist': 'Hirist', 'foundit': 'foundit', 'shine': 'Shine', 'company': 'Company website', 'greenhouse': 'Company website', 'lever': 'Company website', 'ashby': 'Company website', 'workday': 'Company website', 'google_form': None, 'capture': None}
        src = names.get(p)
        if not src:
            return Decision('unknown', source=rid, note="where you found this job isn't recorded")
        if f.is_choice:
            pats = [re.compile(re.escape(src.lower().split()[0]), re.I)]
            if src == 'Company website':
                pats += [re.compile('career|company (site|website|page)|website', re.I)]
            pats += [re.compile('job (portal|board|site)', re.I)] if src not in ('Company website',) else []
            o = pick_options(f.options, pats)
            return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
        return Decision('fill', src, rid)
    if name == '@data_consent':
        if f.kind == 'check':
            return Decision('fill', True, rid)
        yes = [re.compile("^(?!.*\\b(not|disagree|don't|dont|decline|withdraw)\\b)(yes\\b|i agree|i consent|i accept|agree|accept|i acknowledge|acknowledged?|i have (read|reviewed) and (accept|agree|acknowledge)|i confirm|confirm|i (hereby )?declare|i certify|i understand and (accept|agree))", re.I)]
        if f.kind == 'checkbox':
            picked = [o for o in f.options if yes[0].search(norm(o))][:1]
            return Decision('fill', picked, rid) if picked else Decision('unknown', source=rid)
        o = pick_options(f.options, yes)
        return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
    if name == '@opt_out':
        if f.kind in ('check', 'checkbox'):
            return Decision('skip', source=rid, note='marketing opt-in: left unticked')
        o = pick_options(f.options, [re.compile('^no\\b', re.I), re.compile('do not|don.?t|not interested', re.I)])
        return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
    if name == '@relatives':
        why = person.review_company(job.get('company') or '') if person else None
        if why:
            return Decision('unknown', source=rid, note=why)
        if f.is_choice:
            o = pick_options(f.options, [re.compile(p, re.I) for p in ('^no\\b', '^none', 'i do not', 'don.?t')])
            return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
        return Decision('fill', 'No', rid)
    if name == '@specialisation':
        spec = person.specialisation if person else None
        if not (spec and spec.full):
            return Decision('unknown', source=rid, note='no specialisation in person.yaml')
        want = _family_specialisation(job, f, spec)
        if f.is_choice:
            full_rx = '\\s+'.join((re.escape(w) if w != '&' else '(and|&)' for w in spec.full.lower().split()))
            pats = ([re.compile(full_rx, re.I)] if want == spec.full and len(spec.parts) > 1 else []) + [re.compile(f'^{re.escape(want.split()[0].lower())}\\b', re.I), re.compile(re.escape(want.split()[0].lower()), re.I)]
            if f.kind == 'checkbox':
                parts = '|'.join((re.escape(p.lower()) for p in spec.parts)) or re.escape(spec.full.lower())
                picked = [o for o in f.options if re.search(f'^({parts})\\b', norm(o))]
                return Decision('fill', picked, rid) if picked else Decision('unknown', source=rid)
            o = pick_options(f.options, pats)
            return Decision('fill', o, rid) if o else Decision('unknown', source=rid)
        return Decision('fill', want, rid)
    raise RulesError(f'unknown computed value {name} in rule {rid}')

def _from_rule(f: Field, rule: Dict, ctx: Context, data: Dict) -> Decision:
    rid = rule.get('id', '')
    label = f.label
    if rule.get('required_only') and (not f.required):
        return Decision('skip', source=rid, note='optional; left empty (PROFILE.md rule)')
    if rule.get('hurdle'):
        return Decision('hurdle', hurdle=rule['hurdle'], source=rid, note=(rule.get('action') or '').replace('{label}', label))
    if rule.get('skip'):
        return Decision('skip', source=rid)
    if rule.get('leave'):
        return Decision('leave', source=rid, note=rule['leave'])
    if rule.get('value'):
        return _computed(rule['value'], f, rule, ctx, data)
    if f.is_choice:
        if f.kind == 'check':
            if rule['_choose'] and any((p.pattern.startswith('^yes') for p in rule['_choose'])):
                return Decision('fill', True, rid)
            return Decision('unknown', source=rid)
        if f.kind == 'checkbox':
            picked = [o for o in f.options if any((p.search(norm(o)) for p in rule['_choose']))]
            return Decision('fill', picked, rid) if picked else Decision('unknown', source=rid)
        o = pick_options(f.options, rule['_choose']) if rule['_choose'] else None
        if o is None and rule.get('text'):
            o = option_for_text(f.options, str(rule['text']))
        if o is None and f.kind == 'combobox' and f.searchable and rule.get('search'):
            return Decision('fill', {'value': str(rule.get('option') or rule.get('text')), 'search': rule['search']}, rid)
        return Decision('fill', o, rid) if o else Decision('unknown', source=rid, note='none of the options matches the profile answer')
    if f.kind == 'date':
        return Decision('fill', rule['date'], rid) if rule.get('date') else Decision('unknown', source=rid)
    if f.kind == 'number' and rule.get('number') is not None:
        return Decision('fill', str(rule['number']), rid)
    if f.kind == 'number' and rule.get('text') and (not re.fullmatch('[\\d.]+', str(rule['text']))):
        return Decision('unknown', source=rid, note='the form wants a number here')
    if rule.get('text') is not None:
        return Decision('fill', str(rule['text']), rid)
    if rule['_choose']:
        return Decision('unknown', source=rid)
    return Decision('unknown', source=rid)

def _job_only(a: Dict) -> Optional[int]:
    try:
        tags = json.loads(a.get('tags') or '[]')
    except (TypeError, ValueError):
        return None
    for t in tags if isinstance(tags, list) else []:
        if isinstance(t, str) and t.startswith('job:') and t[4:].isdigit():
            return int(t[4:])
    return None

def _from_bank(f: Field, bank: List[Dict], job_id: Optional[int]=None) -> Optional[Decision]:
    best, score = (None, 0.0)
    for a in bank:
        if '{' in a['answer']:
            continue
        only = _job_only(a)
        if only is not None and only != job_id:
            continue
        s = similarity(f.label, a['question'])
        if s > score:
            best, score = (a, s)
    if best is None or score < 0.8:
        return None
    if f.is_choice:
        if f.kind == 'checkbox':
            picked = [o for o in f.options if norm(o) in {norm(x) for x in best['answer'].split(' | ')}]
            return Decision('fill', picked, f'bank:{best['id']}') if picked else None
        o = option_for_text(f.options, best['answer'])
        return Decision('fill', o, f'bank:{best['id']}') if o else None
    if f.kind == 'number' and (not re.fullmatch('-?[\\d.]+', best['answer'].strip())):
        return None
    return Decision('fill', best['answer'], f'bank:{best['id']}')

class Answerer:

    def __init__(self, conn: sqlite3.Connection, cfg: Config):
        self.data = load_form_rules(cfg)
        self.data['_cfg'] = cfg
        self.bank = _bank(conn)

    def decide(self, f: Field, ctx: Context) -> Decision:
        label = norm(f.label)
        if not label:
            return Decision('unknown', note='the question has no label')
        for rule in self.data.get('rules', []):
            kinds = rule.get('kinds')
            if kinds and f.kind not in kinds:
                continue
            if not kinds and f.kind in ('file', 'gfile'):
                continue
            if rule.get('_name') and (not rule['_name'].search(f.name or '')):
                continue
            if rule.get('_match') and rule['_match'].search(label) and (not (rule.get('_not') and rule['_not'].search(label))):
                if rule.get('bank_question') and (not f.is_choice):
                    b = _from_bank(replace(f, label=rule['bank_question']), self.bank, ctx.job.get('id'))
                    if b:
                        return b
                d = _from_rule(f, rule, ctx, self.data)
                if d.action == 'unknown':
                    b = _from_bank(f, self.bank, ctx.job.get('id'))
                    if b:
                        return b
                return d
        b = _from_bank(f, self.bank, ctx.job.get('id'))
        if b:
            return b
        if f.kind in ('file', 'gfile'):
            return Decision('skip')
        return Decision('unknown')
