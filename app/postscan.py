from __future__ import annotations
import hashlib
import json
import re
import sqlite3
import threading
import urllib.parse
from typing import Callable, Dict, List, Optional
from . import audit
from .config import Config
from .db import connect, migrate, utcnow
SCAN_JS = 'async (opts) => {\n  opts = opts || {};\n  const sleep = ms => new Promise(r => setTimeout(r, ms));\n  const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\\.[A-Za-z0-9-]+)*\\.[A-Za-z]{2,}/;\n  const SEL = \'[data-urn*="urn:li:activity"], [data-id*="urn:li:activity"], [data-urn*="urn:li:ugcPost"], \' +\n              \'.feed-shared-update-v2, [role="article"], article\';\n  const expand = () => {\n    let n = 0;\n    for (const b of document.querySelectorAll(\'button, [role="button"]\')) {\n      const t = ((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")).trim().toLowerCase();\n      if (/^(…|\\.\\.\\.)?\\s*(see )?more\\b/.test(t) || /see more, visually reveals/.test(t) ||\n          (b.className && String(b.className).includes("see-more"))) {\n        if (/more (results|posts|jobs|comments|replies)/.test(t)) continue;\n        try { b.click(); n++; } catch (e) {}\n      }\n    }\n    return n;\n  };\n  const scrolls = Math.min(Number(opts.scrolls) || 0, 30);\n  for (let i = 0; i < scrolls; i++) {\n    expand();\n    window.scrollBy(0, Math.round(window.innerHeight * 0.9));\n    await sleep(Number(opts.pause) || 1500);\n  }\n  expand();\n  await sleep(700);\n  const chosen = [], posts = [];\n  for (const el of document.querySelectorAll(SEL)) {\n    if (chosen.some(c => c.contains(el))) continue;            // inside a post already taken (reposts, comments)\n    const text = (el.innerText || "").trim();\n    if (text.length < 60 || text.length > 15000) continue;\n    chosen.push(el);\n    const holder = el.matches(\'[data-urn], [data-id]\') ? el : (el.closest(\'[data-urn], [data-id]\') || el);\n    const urn = ((holder.getAttribute("data-urn") || holder.getAttribute("data-id") || "")\n                  .match(/urn:li:(activity|ugcPost):\\d+/) || [""])[0];\n    let link = urn ? "https://www.linkedin.com/feed/update/" + urn + "/" : "";\n    if (!link) {\n      const a = el.querySelector(\'a[href*="/feed/update/"], a[href*="/posts/"]\');\n      if (a) link = a.href.split("?")[0];\n    }\n    const author = (el.querySelector(\'.update-components-actor__title, .update-components-actor__name, \' +\n                                     \'.feed-shared-actor__name, h2, h3\') || {}).innerText || "";\n    if (opts.all || EMAIL.test(text)) posts.push({text: text.slice(0, 15000), url: link, author: author.trim().slice(0, 200)});\n  }\n  if (!chosen.length) {                                          // not a feed: the page itself as one post\n    const text = (document.body ? document.body.innerText : "").trim();\n    if (text.length >= 60 && (opts.all || EMAIL.test(text)))\n      posts.push({text: text.slice(0, 20000), url: location.href, author: document.title.slice(0, 200)});\n  }\n  return {url: location.href, title: document.title, total: chosen.length || (posts.length ? 1 : 0),\n          posts: posts.slice(0, Number(opts.max) || 60)};\n}'
HIRING = re.compile("\\bhiring\\b|we(?:'| a)re looking|looking for|opening|vacanc|position|\\brole\\b|\\bjob\\b|opportunit|join (?:our|us|the)|(?:send|share|mail|email|drop|forward)\\s+(?:your|me|us|the)?\\s*(?:updated\\s+)?(?:cv|resume|résumé|profile)|apply|candidates?|immediate joiner|walk-?in", re.I)
MAX_POSTS = 60
ASK = '("send your CV" OR "share your resume" OR "send your resume" OR "share your CV" OR "drop your CV")'

def linkedin_search_url(keywords: str, posted: str='past-24h') -> str:
    q = {'keywords': keywords, 'origin': 'FACETED_SEARCH', 'sortBy': '"date_posted"'}
    if posted:
        q['datePosted'] = f'"{posted}"'
    return 'https://www.linkedin.com/search/results/content/?' + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)

def linkedin_searches(cfg: Config, posted: str='past-24h') -> List[Dict[str, str]]:
    out = [{'label': 'Any MBA role', 'url': linkedin_search_url(f'hiring MBA {ASK}', posted)}]
    for k in cfg.search.keywords:
        out.append({'label': k, 'url': linkedin_search_url(f'hiring "{k}" {ASK}', posted)})
    return out

def _hash(text: str) -> str:
    return hashlib.sha256(re.sub('\\s+', ' ', text.lower()).strip()[:3000].encode('utf-8')).hexdigest()[:16]

def _seen(conn: sqlite3.Connection, url: str, h: str) -> bool:
    if url and conn.execute('SELECT 1 FROM captures WHERE url = ? LIMIT 1', (url,)).fetchone():
        return True
    return bool(conn.execute('SELECT 1 FROM captures WHERE note LIKE ? LIMIT 1', (f'%scan:{h}%',)).fetchone())

def save_post(conn: sqlite3.Connection, cfg: Config, post: Dict, *, kind: str='page_scan', page: str='', client_factory=None) -> Dict:
    from .capture import CaptureError, emails_in, ext_preview, ext_save, new_capture
    from .forwards import looks_like_company, looks_like_role
    text = str(post.get('text') or '').strip()[:20000]
    url = str(post.get('url') or '').strip()
    if url and (not url.startswith('https://')):
        url = ''
    own = {a.address.lower() for a in cfg.gmail.accounts} | {cfg.addresses.send_from.lower()}
    found = [a for a in emails_in(text) if a.lower() not in own]
    out: Dict = {'url': url, 'author': str(post.get('author') or '')[:200]}
    if not found:
        return {**out, 'status': 'no_email'}
    if not HIRING.search(text):
        return {**out, 'status': 'not_hiring'}
    h = _hash(text)
    if _seen(conn, url, h):
        return {**out, 'status': 'seen'}
    try:
        cid = new_capture(conn, cfg, kind=kind, url=url, title=out['author'], text=text, fetch=False)
    except CaptureError as exc:
        return {**out, 'status': 'error', 'note': str(exc)}
    with conn:
        conn.execute('UPDATE captures SET note = ? WHERE id = ?', (f'scan:{h} · {kind.replace('_', ' ')}' + (f' · {page[:200]}' if page else ''), cid))
    pv = ext_preview(conn, cfg, cid)
    f = dict(pv['fields'])
    f['apply_email'] = found[0]
    out.update(capture_id=cid, company=f['company'], role=f['role_title'], address=f['apply_email'])
    if not (looks_like_company(f['company']) and looks_like_role(f['role_title'], pv)):
        return {**out, 'status': 'needs_you'}
    try:
        r = ext_save(conn, cfg, cid, f, client_factory=client_factory)
    except CaptureError as exc:
        return {**out, 'status': 'needs_you', 'note': str(exc)}
    if r.get('duplicate'):
        return {**out, 'status': 'duplicate'}
    draft = r.get('draft') or {}
    out.update(status='saved', job_id=r.get('job_id'), drafted=draft.get('state') == 'draft', draft_state=draft.get('state'), draft_error=r.get('draft_error') or draft.get('hurdle_reason'))
    if len(found) > 1 and draft.get('id'):
        row = conn.execute('SELECT warnings FROM applications WHERE id = ?', (draft['id'],)).fetchone()
        if row is not None:
            note = f"the post gives {len(found)} addresses; {found[0]} was used: check it's the right one"
            with conn:
                conn.execute('UPDATE applications SET warnings = ? WHERE id = ?', (json.dumps(json.loads(row['warnings'] or '[]') + [note]), draft['id']))
    return out
SCANS: Dict[int, Dict] = {}
_lock = threading.Lock()
_next = [0]
LABELS = {'saved': 'saved', 'duplicate': 'already applied', 'needs_you': 'left for you on Mail and forms', 'seen': 'scanned before', 'not_hiring': 'not a hiring post', 'no_email': 'no email address', 'error': 'error'}

def summary(results: List[Dict]) -> Dict[str, int]:
    c: Dict[str, int] = {}
    for r in results:
        c[r['status']] = c.get(r['status'], 0) + 1
    c['drafted'] = sum((1 for r in results if r.get('drafted')))
    return c

def describe(scan: Dict) -> str:
    c = summary(scan.get('results') or [])
    parts = [f'{c.get('drafted', 0)} drafted'] + [f'{c[k]} {LABELS[k]}' for k in LABELS if c.get(k) and k != 'no_email']
    return f'{scan.get('with_email', 0)} post(s) with an email: ' + ', '.join(parts)

def start(cfg: Config, page: Dict, *, kind: str='page_scan', actor: str='me', client_factory=None, wait: bool=False) -> Dict:
    posts = [p for p in page.get('posts') or [] if isinstance(p, dict)][:MAX_POSTS]
    with _lock:
        _next[0] += 1
        sid = _next[0]
        SCANS[sid] = {'id': sid, 'page': str(page.get('url') or '')[:500], 'total': int(page.get('total') or 0), 'with_email': len(posts), 'done': 0, 'results': [], 'status': 'running', 'started_at': utcnow()}
    scan = SCANS[sid]

    def work():
        conn = connect(cfg.db_path)
        try:
            migrate(conn)
            for p in posts:
                try:
                    r = save_post(conn, cfg, p, kind=kind, page=scan['page'], client_factory=client_factory)
                except Exception as exc:
                    r = {'status': 'error', 'note': f'{type(exc).__name__}: {exc}'[:200], 'url': p.get('url')}
                scan['results'].append(r)
                scan['done'] += 1
            scan['status'] = 'done'
            scan['text'] = describe(scan)
            with conn:
                audit.log(conn, actor, 'scan.done', details={'kind': kind, 'page': scan['page'], 'total': scan['total'], 'with_email': len(posts), 'counts': summary(scan['results']), 'results': scan['results'][:60]})
        except Exception as exc:
            scan['status'], scan['text'] = ('failed', f'{type(exc).__name__}: {exc}'[:300])
        finally:
            conn.close()
    t = threading.Thread(target=work, name='job-assistant-scan', daemon=True)
    t.start()
    if wait:
        t.join()
    return {'scan_id': sid, 'total': scan['total'], 'with_email': len(posts)}

def status(sid: int) -> Optional[Dict]:
    s = SCANS.get(sid)
    if s is None:
        return None
    return {k: s.get(k) for k in ('id', 'page', 'total', 'with_email', 'done', 'status', 'text')} | {'results': [{k: r.get(k) for k in ('status', 'company', 'role', 'address', 'drafted', 'draft_error', 'url')} | {'label': LABELS.get(r.get('status'), r.get('status'))} for r in s['results']]}

def recent(conn: sqlite3.Connection, limit: int=5) -> List[Dict]:
    rows = conn.execute("SELECT ts, details FROM audit_log WHERE action = 'scan.done' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        try:
            d = json.loads(r['details'] or '{}')
        except ValueError:
            d = {}
        c = d.get('counts') or {}
        out.append({'ts': r['ts'], 'page': d.get('page') or '', 'kind': d.get('kind'), 'with_email': d.get('with_email', 0), 'drafted': c.get('drafted', 0), 'counts': c, 'saved': [x for x in d.get('results') or [] if x.get('status') == 'saved']})
    return out
