from __future__ import annotations
import re
from pathlib import Path
from typing import Dict, List
SECTIONS = ['Name', 'Contact', 'Headlines', 'Summaries', 'Experience', 'Projects', 'Education', 'MBA coursework', 'Skills', 'Certifications', 'Languages']
WITH_ITEMS = {'Experience', 'Projects', 'Education', 'Skills'}
DETAILS = {'when': 'dates', 'where': 'org', 'about': 'about', 'coursework': 'coursework'}

class MasterError(Exception):
    pass

def _uniq(xs: List[str]) -> List[str]:
    out: List[str] = []
    for x in xs:
        if x and x not in out:
            out.append(x)
    return out

def from_versions(vs: Dict[str, Dict], person) -> Dict:
    edu = [{k: v for k, v in e.model_dump().items() if v} for e in person.education]
    m: Dict = {'name': person.name, 'contact': list(person.contact), 'headlines': [], 'summaries': [], 'experience': [], 'projects': [], 'education': edu, 'coursework': [], 'skills': [], 'certifications': [], 'languages': list(person.languages)}
    items = {'experience': {}, 'projects': {}}
    skills: Dict[str, List[str]] = {}
    for v in vs.values():
        m['headlines'].append(v['headline'])
        m['summaries'].append(v['summary'])
        m['coursework'].append(v['side']['mba_coursework'])
        for title, text in v['side']['skills']:
            skills.setdefault(title, []).append(text)
        m['certifications'] += v['side']['certs']
        for sec in v['sections']:
            kind = 'experience' if sec['title'].lower().startswith('professional') else 'projects'
            for it in sec['items']:
                e = items[kind].setdefault(it['title'], {'title': it['title'], 'dates': it.get('dates'), 'org': it.get('org'), 'about': [], 'bullets': []})
                if it.get('desc'):
                    e['about'].append(it['desc'])
                e['bullets'] += it['bullets']
    for kind in items:
        for e in items[kind].values():
            e['about'], e['bullets'] = (_uniq(e['about']), _uniq(e['bullets']))
            m[kind].append({k: v for k, v in e.items() if v})
    for k in ('headlines', 'summaries', 'coursework', 'certifications'):
        m[k] = _uniq(m[k])
    m['skills'] = [{'title': t, 'lines': _uniq(x)} for t, x in skills.items()]
    return m

def to_markdown(m: Dict) -> str:
    out = ['# Master CV', '', '> Every line of your CV, once. For each job Jarbis (Claude) picks from these lines, word for word, and', '> builds a one-page CV. Add or change a line here when your CV should say something new (facts only from', '> PROFILE.md). Lines starting with > are notes. Made from your six CV versions on 8 Dec 2026.', '']

    def lines(title, xs):
        out.extend([f'## {title}'] + [f'- {x}' for x in xs] + [''])
    out += ['## Name', m['name'], '']
    lines('Contact', m['contact'])
    lines('Headlines', m['headlines'])
    lines('Summaries', m['summaries'])
    for title, key in (('Experience', 'experience'), ('Projects', 'projects'), ('Education', 'education')):
        out += [f'## {title}', '']
        for it in m[key]:
            out.append(f'### {it['title']}')
            if it.get('dates'):
                out.append(f'When: {it['dates']}')
            if it.get('org'):
                out.append(f'Where: {it['org']}')
            for a in it.get('about') or []:
                out.append(f'About: {a}')
            if it.get('coursework'):
                out.append(f'Coursework: {it['coursework']}')
            out += [f'- {b}' for b in it.get('bullets') or []] + ['']
    lines('MBA coursework', m['coursework'])
    out += ['## Skills', '']
    for g in m['skills']:
        out += [f'### {g['title']}'] + [f'- {x}' for x in g['lines']] + ['']
    lines('Certifications', m['certifications'])
    lines('Languages', m['languages'])
    return '\n'.join(out).rstrip() + '\n'

def parse(text: str) -> Dict:
    m: Dict = {'name': '', 'contact': [], 'headlines': [], 'summaries': [], 'experience': [], 'projects': [], 'education': [], 'coursework': [], 'skills': [], 'certifications': [], 'languages': []}
    key_of = {'Name': 'name', 'Contact': 'contact', 'Headlines': 'headlines', 'Summaries': 'summaries', 'Experience': 'experience', 'Projects': 'projects', 'Education': 'education', 'MBA coursework': 'coursework', 'Skills': 'skills', 'Certifications': 'certifications', 'Languages': 'languages'}
    sec, item = (None, None)
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith('>') or s.startswith('# '):
            continue
        if s.startswith('## '):
            title = s[3:].strip()
            if title not in key_of:
                raise MasterError(f"line {n}: unknown section '{title}' (known: {', '.join(SECTIONS)})")
            sec, item = (title, None)
            continue
        if sec is None:
            raise MasterError(f"line {n}: text before the first '## Section'")
        if s.startswith('### '):
            if sec not in WITH_ITEMS:
                raise MasterError(f"line {n}: '### …' items belong under {', '.join(sorted(WITH_ITEMS))}")
            item = {'title': s[4:].strip(), 'about': [], 'bullets': []} if sec != 'Skills' else {'title': s[4:].strip(), 'lines': []}
            m[key_of[sec]].append(item)
            continue
        if sec == 'Name':
            m['name'] = s
            continue
        d = re.match('^(When|Where|About|Coursework):\\s*(.+)$', s)
        if d and sec in ('Experience', 'Projects', 'Education'):
            if item is None:
                raise MasterError(f"line {n}: '{d.group(1)}:' needs a '### item' above it")
            k = DETAILS[d.group(1).lower()]
            if k == 'about':
                item['about'].append(d.group(2).strip())
            else:
                item[k] = d.group(2).strip()
            continue
        if s.startswith('- '):
            val = s[2:].strip()
            if sec in WITH_ITEMS:
                if item is None:
                    raise MasterError(f"line {n}: a '- line' under {sec} needs a '### item' above it")
                item['lines' if sec == 'Skills' else 'bullets'].append(val)
            else:
                m[key_of[sec]].append(val)
            continue
        raise MasterError(f"line {n}: can't place '{s[:60]}'")
    for kind in ('experience', 'projects', 'education'):
        for it in m[kind]:
            if not it['about']:
                it.pop('about')
            if not it['bullets']:
                it.pop('bullets')
    if not (m['name'] and m['headlines'] and m['summaries'] and m['experience']):
        raise MasterError('the master CV needs a Name, Headlines, Summaries and Experience')
    return m

def load(path: Path) -> Dict:
    return parse(path.read_text(encoding='utf-8'))
