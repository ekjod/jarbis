from __future__ import annotations
import json
import sqlite3
from typing import Dict, List
from .. import audit
from ..db import utcnow
from .answers import similarity
GROUP_AT = 0.6

def open_groups(conn: sqlite3.Connection) -> List[Dict]:
    rows = [dict(r) for r in conn.execute("SELECT q.*, j.company, j.role_title, a.state AS app_state FROM questions q JOIN jobs j ON j.id = q.job_id JOIN applications a ON a.id = q.application_id WHERE q.status = 'open' ORDER BY q.created_at, q.id")]
    groups: List[Dict] = []
    for q in rows:
        q['options'] = json.loads(q['options'] or '[]')
        if q.get('draft'):
            groups.append({'questions': [q]})
            continue
        for g in groups:
            if g['questions'][0].get('draft'):
                continue
            lead = g['questions'][0]
            same_kind = bool(lead['options']) == bool(q['options'])
            if same_kind and (q['norm'] == lead['norm'] or similarity(q['text'], lead['text']) >= GROUP_AT):
                g['questions'].append(q)
                break
        else:
            groups.append({'questions': [q]})
    for i, g in enumerate(groups):
        lead = g['questions'][0]
        g['key'] = lead['id']
        g['text'] = lead['text']
        g['kind'] = lead['kind']
        opts: List[str] = []
        for q in g['questions']:
            opts += [o for o in q['options'] if o not in opts]
        g['options'] = opts
        g['applications'] = sorted({q['application_id'] for q in g['questions']})
        g['since'] = lead['created_at']
        g['draft'] = lead.get('draft') or ''
        g['draft_note'] = lead.get('draft_note') or ''
        g['suggestion'] = lead.get('suggestion') or ''
        g['suggestion_status'] = lead.get('suggestion_status') or ''
        g['suggestion_note'] = lead.get('suggestion_note') or ''
    return groups

def by_wording(groups: List[Dict]) -> List[Dict]:
    out: List[Dict] = []
    for g in groups:
        norms: Dict[str, List[Dict]] = {}
        for q in g['questions']:
            norms.setdefault(q['norm'], []).append(q)
        if len(norms) == 1:
            out.append(g)
            continue
        for qs in norms.values():
            lead = qs[0]
            opts: List[str] = []
            for q in qs:
                opts += [o for o in q['options'] if o not in opts]
            out.append({**g, 'questions': qs, 'key': lead['id'], 'text': lead['text'], 'kind': lead['kind'], 'options': opts, 'applications': sorted({q['application_id'] for q in qs}), 'since': lead['created_at'], 'suggestion': lead.get('suggestion') or '', 'suggestion_status': lead.get('suggestion_status') or '', 'suggestion_note': lead.get('suggestion_note') or ''})
    return out

def answer_group(conn: sqlite3.Connection, question_ids: List[int], answer: str, actor: str='me') -> Dict:
    answer = (answer or '').strip()
    if not answer:
        raise ValueError('Write an answer first.')
    qs = [dict(r) for r in conn.execute(f"SELECT * FROM questions WHERE id IN ({','.join('?' * len(question_ids))}) AND status = 'open'", question_ids)]
    if not qs:
        raise ValueError('Those questions are already answered.')
    now = utcnow()
    saved: Dict[str, int] = {}
    with conn:
        pos = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM answers WHERE kind = 'bank'").fetchone()[0]
        for q in qs:
            if q.get('draft'):
                aid = conn.execute("INSERT INTO answers (kind, question, answer, rule, tags, position, verified, source, created_at, updated_at) VALUES ('bank', ?, ?, NULL, ?, ?, 1, 'me', ?, ?)", (q['text'], answer, json.dumps(['form', 'written', f'job:{q['job_id']}']), pos, now, now)).lastrowid
                pos += 1
                audit.log(conn, actor, 'answer.from_draft', 'answer', aid, {'question': q['text'], 'edited': answer.strip() != (q['draft'] or '').strip()})
                conn.execute("UPDATE questions SET status = 'answered', answer_id = ?, answered_at = ? WHERE id = ?", (aid, now, q['id']))
                continue
            if q['norm'] not in saved:
                existing = conn.execute("SELECT id FROM answers WHERE kind = 'bank' AND lower(question) = lower(?)", (q['text'],)).fetchone()
                if existing:
                    conn.execute("UPDATE answers SET answer = ?, verified = 1, source = 'me', updated_at = ? WHERE id = ?", (answer, now, existing[0]))
                    saved[q['norm']] = existing[0]
                else:
                    saved[q['norm']] = conn.execute("INSERT INTO answers (kind, question, answer, rule, tags, position, verified, source, created_at, updated_at) VALUES ('bank', ?, ?, NULL, ?, ?, 1, 'me', ?, ?)", (q['text'], answer, json.dumps(['form']), pos, now, now)).lastrowid
                    pos += 1
                audit.log(conn, actor, 'answer.from_question', 'answer', saved[q['norm']], {'question': q['text'], 'answer': answer})
            conn.execute("UPDATE questions SET status = 'answered', answer_id = ?, answered_at = ? WHERE id = ?", (saved[q['norm']], now, q['id']))
    apps = sorted({q['application_id'] for q in qs})
    ready = [a for a in apps if not conn.execute("SELECT 1 FROM questions WHERE application_id = ? AND status = 'open'", (a,)).fetchone()]
    return {'answers': list(saved.values()), 'applications': apps, 'ready': ready}

def dismiss(conn: sqlite3.Connection, question_ids: List[int], actor: str='me') -> None:
    with conn:
        conn.execute(f"UPDATE questions SET status = 'dismissed' WHERE id IN ({','.join('?' * len(question_ids))})", question_ids)
        audit.log(conn, actor, 'questions.dismissed', details={'ids': question_ids})

def open_count(conn: sqlite3.Connection) -> int:
    return len(open_groups(conn))
