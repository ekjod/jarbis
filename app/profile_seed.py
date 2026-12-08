from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from . import audit
from .db import utcnow
SOURCE = 'PROFILE.md'

class AlreadySeeded(Exception):
    pass

@dataclass
class Line:
    no: int
    end: int
    section: str
    subsection: str
    indent: int
    kind: str
    text: str
    number: Optional[int] = None
_BULLET = re.compile('^[-*]\\s+(.*)$')
_NUMBERED = re.compile('^(\\d+)[.)]\\s+(.*)$')

def scan(md: str) -> List[Line]:
    out: List[Line] = []
    section, subsection = ('About this file', '')
    table_open = False
    for no, raw in enumerate(md.splitlines(), start=1):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped == '---':
            table_open = False
            continue
        if line.startswith('# '):
            continue
        if line.startswith('## '):
            section, subsection, table_open = (line[3:].strip(), '', False)
            continue
        if line.startswith('### '):
            subsection, table_open = (line[4:].strip(), False)
            continue
        indent = len(line) - len(line.lstrip(' '))
        number = None
        if stripped.startswith('|'):
            if re.fullmatch('\\|?\\s*:?-{2,}:?\\s*(\\|\\s*:?-{2,}:?\\s*)*\\|?', stripped):
                kind = 'table_sep'
            elif not table_open:
                kind, table_open = ('table_header', True)
            else:
                kind = 'table_row'
            text = stripped
        elif _BULLET.match(stripped):
            kind, text = ('bullet', _BULLET.match(stripped).group(1))
        elif _NUMBERED.match(stripped):
            m = _NUMBERED.match(stripped)
            kind, text, number = ('numbered', m.group(2), int(m.group(1)))
        else:
            kind, text = ('text', stripped)
            if indent > 0 and out and (out[-1].section == section) and (out[-1].subsection == subsection):
                out[-1].text += '\n' + stripped
                out[-1].end = no
                continue
        out.append(Line(no, no, section, subsection, indent, kind, text, number))
    return out

def content_line_numbers(md: str) -> List[int]:
    nums: List[int] = []
    for ln in scan(md):
        if ln.kind in ('table_header', 'table_sep'):
            continue
        nums.extend(range(ln.no, ln.end + 1))
    return nums

def split_key_value(text: str, max_key: int=100) -> Tuple[Optional[str], str]:
    first, _, rest = text.partition('\n')
    if first.endswith(':') and len(first) - 1 <= max_key and (not first.startswith('"')):
        return (first[:-1].strip(), rest.strip())
    if first.startswith('"'):
        return (None, text)
    depth, in_quote = (0, False)
    for i, ch in enumerate(first):
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote and ch in '([{':
            depth += 1
        elif not in_quote and ch in ')]}':
            depth = max(0, depth - 1)
        elif not in_quote and depth == 0:
            if first.startswith(': ', i) or first.startswith(' — ', i):
                key = first[:i].strip()
                sep_len = 2 if first.startswith(': ', i) else 3
                value = first[i + sep_len:].strip()
                if key and value and (len(key) <= max_key):
                    if rest:
                        value += '\n' + rest
                    return (key, value)
                break
    return (None, text)

def strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and (s[-1] == '"'):
        return s[1:-1]
    return s
_NOTE = re.compile('\\s*\\[([^\\]]+)\\]\\s*$')

def split_note(text: str) -> Tuple[str, Optional[str]]:
    m = _NOTE.search(text)
    if not m:
        return (text, None)
    return (text[:m.start()].rstrip(), m.group(1))
_NUM = re.compile('₹\\s?\\d[\\d,]*(?:\\.\\d+)?(?:\\s?(?:Cr|LPA))?|\\$\\d[\\d,]*(?:\\.\\d+)?(?:/kg)?|\\d[\\d,]*(?:\\.\\d+)?(?:\\s?%|×|x\\b|\\+|-point|-hr|-milestone|s\\b)?')

def extract_numbers(text: str) -> List[str]:
    seen: List[str] = []
    for m in _NUM.finditer(text):
        tok = m.group(0).strip()
        if tok and tok not in seen:
            seen.append(tok)
    return seen

def depth_of(indent: int) -> int:
    if indent == 0:
        return 0
    return 1 if indent <= 3 else 2

def _approval_source(lines: List[Line]) -> str:
    for ln in lines:
        if ln.section == 'Answer Bank':
            m = re.search('draft approved (\\d{1,2} \\w{3,9} \\d{4})', ln.text)
            if m:
                for fmt in ('%d %b %Y', '%d %B %Y'):
                    try:
                        d = dt.datetime.strptime(m.group(1), fmt).date()
                        return f'draft approved {d.isoformat()}'
                    except ValueError:
                        pass
    return SOURCE

@dataclass
class Parsed:
    items: List[dict] = field(default_factory=list)
    facts: List[dict] = field(default_factory=list)
    answers: List[dict] = field(default_factory=list)
    cvs: List[dict] = field(default_factory=list)
_ROLE_SUB = re.compile('^\\d+\\)\\s*(.+?)\\s+—\\s+(.+)$')
_ANSWER_SUB = re.compile('^(\\d+)\\.\\s+(.+)$')
_EXPERIENCE_META = ('Descriptor:', 'Reason for leaving:', 'Interview line', 'Fact bank only')

def parse_profile(md: str) -> Parsed:
    lines = scan(md)
    p = Parsed()
    pos = 0
    approval = _approval_source(lines)

    def item(ln: Line, key: Optional[str], value: str) -> None:
        nonlocal pos
        pos += 1
        p.items.append(dict(section=ln.section, subsection=ln.subsection, item_key=key, value=value, depth=depth_of(ln.indent), position=pos, source_line=ln.no, source_line_end=ln.end))

    def kv_item(ln: Line) -> None:
        key, value = split_key_value(ln.text)
        item(ln, key, value)

    def fact(ln: Line, category: str, entity: str, role: Optional[str], text: str, on_cv: bool, is_sim: bool, note: Optional[str]=None) -> None:
        nonlocal pos
        pos += 1
        clean, line_note = split_note(text)
        note = '; '.join((n for n in (note, line_note) if n)) or None
        p.facts.append(dict(category=category, entity=entity, role=role, text=clean, note=note, numbers=json.dumps(extract_numbers(clean), ensure_ascii=False), on_cv=int(on_cv), is_simulation=int(is_sim), position=pos, source_text=ln.text, source_line=ln.no, source_line_end=ln.end))

    def answer(kind: str, question: str, text: str, start: int, end: int, rule: Optional[str]=None, tags: Optional[List[str]]=None) -> None:
        nonlocal pos
        pos += 1
        tags = list(tags or [])
        if '{' in text and 'template' not in tags:
            tags.append('template')
        p.answers.append(dict(kind=kind, question=question, answer=text, rule=rule, tags=json.dumps(tags), position=pos, source=approval, source_line=start, source_line_end=end))
    groups: List[Tuple[str, str, List[Line]]] = []
    for ln in lines:
        if not groups or groups[-1][0] != ln.section or groups[-1][1] != ln.subsection:
            groups.append((ln.section, ln.subsection, []))
        groups[-1][2].append(ln)
    role_families: Dict[str, List[str]] = {}
    table_rows: List[Line] = []
    for section, sub, glines in groups:
        if section == 'Experience' and _ROLE_SUB.match(sub):
            role, org = _ROLE_SUB.match(sub).groups()
            entity = org.split(',')[0].strip()
            in_fact_bank_only = False
            for i, ln in enumerate(glines):
                if ln.indent == 0:
                    in_fact_bank_only = ln.text.startswith('Fact bank only')
                if i == 0 and ln.kind == 'bullet':
                    item(ln, 'Dates · type', ln.text)
                elif ln.indent == 0 and ln.text.startswith(_EXPERIENCE_META):
                    kv_item(ln)
                elif ln.indent > 0 and in_fact_bank_only:
                    fact(ln, 'experience', entity, role, ln.text, on_cv=False, is_sim=False)
                else:
                    fact(ln, 'experience', entity, role, ln.text, on_cv=True, is_sim=False)
            continue
        if section == 'Projects' and (not sub.startswith('Lead project')):
            sub_clean, sub_note = split_note(sub)
            sub_fact_bank = bool(sub_note and 'fact bank' in sub_note)
            sub_sim = sub.startswith('Simulations')
            current: Optional[dict] = None

            def close(cur: Optional[dict]) -> None:
                if cur and cur['children'] == 0:
                    ln = cur['line']
                    ent = ln.text.split(':', 1)[0].strip()
                    fact(ln, 'project', ent, None, ln.text, on_cv=cur['on_cv'], is_sim=cur['sim'], note=cur['note'])
            for ln in glines:
                if ln.kind == 'numbered' and ln.indent == 0:
                    close(current)
                    title, title_note = split_note(ln.text)
                    on_cv = not (sub_fact_bank or (title_note and 'fact bank' in title_note))
                    sim = sub_sim or '(Simulation)' in title
                    note = '; '.join((n for n in (sub_note if sub_fact_bank else None, title_note) if n)) or None
                    current = dict(line=ln, title=title, on_cv=on_cv, sim=sim, note=note, children=0)
                elif ln.indent > 0 and current is not None:
                    if current['children'] == 0:
                        item(current['line'], None, current['line'].text)
                    current['children'] += 1
                    fact(ln, 'project', current['title'], None, ln.text, on_cv=current['on_cv'], is_sim=current['sim'], note=current['note'])
                else:
                    kv_item(ln)
            close(current)
            continue
        if section == 'Answer Bank' and _ANSWER_SUB.match(sub):
            title = _ANSWER_SUB.match(sub).group(2).strip()
            rules = [ln for ln in glines if ln.text.startswith('Rule:')]
            body = [ln for ln in glines if not ln.text.startswith('Rule:')]
            rule = '\n'.join((r.text[len('Rule:'):].strip() for r in rules)) or None
            block_end = max((ln.end for ln in glines))
            labelled = [ln for ln in body if re.match('^(Full|Short \\([^)]*\\)):\\s', ln.text)]
            tags = ['template'] if 'template' in title.lower() else []
            if body and len(labelled) == len(body):
                for j, ln in enumerate(body):
                    label, txt = ln.text.split(': ', 1)
                    q = title if label == 'Full' else f'{title} — {label[0].lower() + label[1:]}'
                    end = block_end if j == len(body) - 1 else ln.end
                    answer('bank', q, strip_quotes(txt), ln.no, end, rule=rule, tags=tags)
            elif body and all((ln.kind == 'numbered' for ln in body)):
                txt = '\n'.join((f'{ln.number}. {strip_quotes(ln.text)}' for ln in body))
                answer('bank', title, txt, body[0].no, block_end, rule=rule, tags=tags)
            elif body:
                txt = strip_quotes('\n'.join((ln.text for ln in body)))
                answer('bank', title, txt, body[0].no, block_end, rule=rule, tags=tags)
            continue
        if section == 'Standard Answers':
            for ln in glines:
                key, value = split_key_value(ln.text)
                if key:
                    answer('standard', key, value, ln.no, ln.end, tags=['standard'])
                else:
                    kv_item(ln)
            continue
        if section == 'CV Versions':
            for ln in glines:
                if ln.kind == 'table_row':
                    table_rows.append(ln)
                elif ln.kind in ('table_header', 'table_sep'):
                    continue
                else:
                    kv_item(ln)
                    if sub.startswith('Role family') and ln.kind == 'bullet':
                        key, value = split_key_value(ln.text)
                        if key and len(key) <= 10:
                            role_families[key] = _split_families(value)
            continue
        for ln in glines:
            kv_item(ln)
    for ln in table_rows:
        cells = [c.strip() for c in ln.text.strip('|').split('|')]
        if len(cells) < 3:
            continue
        label_text, file_name, build = (cells[0], cells[1], cells[2])
        letter = label_text.split(' – ')[0].strip()
        slug_part = re.sub('^.*?_CV_', '', file_name.rsplit('.', 1)[0])
        slug = re.sub('[^a-z0-9]+', '_', slug_part.lower()).strip('_') or letter.lower()
        p.cvs.append(dict(label=slug, display_name=label_text, file_name=file_name, role_families=json.dumps(role_families.get(letter, []), ensure_ascii=False), notes=f'Build order: {build}', source_line=ln.no))
    return p

def _split_families(value: str) -> List[str]:
    out: List[str] = []
    for tok in [t.strip() for t in value.split(', ') if t.strip()]:
        if out and re.fullmatch('[A-C]( or [A-C])?', tok):
            out[-1] += ', ' + tok
        else:
            out.append(tok)
    return out

def profile_is_seeded(conn: sqlite3.Connection) -> bool:
    n = conn.execute('SELECT (SELECT COUNT(*) FROM profile_items) + (SELECT COUNT(*) FROM facts) + (SELECT COUNT(*) FROM answers)').fetchone()[0]
    return n > 0

def seed_profile(conn: sqlite3.Connection, md: str, *, replace: bool=False, actor: str='system') -> dict:
    if profile_is_seeded(conn) and (not replace):
        raise AlreadySeeded('PROFILE.md is already imported. To re-import it, run: python -m app.cli seed --replace')
    parsed = parse_profile(md)
    now = utcnow()
    with conn:
        if replace:
            conn.execute('DELETE FROM profile_items')
            conn.execute('DELETE FROM facts')
            conn.execute('DELETE FROM answers')
        for it in parsed.items:
            conn.execute('INSERT INTO profile_items (section, subsection, item_key, value, depth, position, verified, source, source_line, source_line_end, created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?,?,?,?)', (it['section'], it['subsection'], it['item_key'], it['value'], it['depth'], it['position'], SOURCE, it['source_line'], it['source_line_end'], now, now))
        for f in parsed.facts:
            conn.execute('INSERT INTO facts (category, entity, role, text, note, numbers, on_cv, is_simulation, position, verified, source, source_text, source_line, source_line_end, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)', (f['category'], f['entity'], f['role'], f['text'], f['note'], f['numbers'], f['on_cv'], f['is_simulation'], f['position'], SOURCE, f['source_text'], f['source_line'], f['source_line_end'], now, now))
        for a in parsed.answers:
            conn.execute('INSERT INTO answers (kind, question, answer, rule, tags, position, verified, source, source_line, source_line_end, created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?,?,?,?)', (a['kind'], a['question'], a['answer'], a['rule'], a['tags'], a['position'], a['source'], a['source_line'], a['source_line_end'], now, now))
        for c in parsed.cvs:
            existing = conn.execute('SELECT id FROM cv_versions WHERE label = ?', (c['label'],)).fetchone()
            if existing:
                conn.execute('UPDATE cv_versions SET display_name=?, file_name=?, role_families=?, notes=?, source=?, source_line=?, updated_at=? WHERE id=?', (c['display_name'], c['file_name'], c['role_families'], c['notes'], SOURCE, c['source_line'], now, existing['id']))
            else:
                conn.execute('INSERT INTO cv_versions (label, display_name, file_name, role_families, notes, source, source_line, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)', (c['label'], c['display_name'], c['file_name'], c['role_families'], c['notes'], SOURCE, c['source_line'], now, now))
        counts = dict(profile_items=len(parsed.items), facts=len(parsed.facts), answers=len(parsed.answers), cv_versions=len(parsed.cvs))
        audit.log(conn, actor, 'profile.seed', details=dict(counts=counts, replace=replace, profile_sha256=hashlib.sha256(md.encode('utf-8')).hexdigest()))
    return counts
