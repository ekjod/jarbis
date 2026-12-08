from __future__ import annotations
import json
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import yaml
from .. import audit
from ..config import Config
from ..db import utcnow
from .feeds import ats_links, greenhouse_name
from .http import Blocked, FeedError, NotFound, PoliteClient
SUFFIX = re.compile('\\b(pvt|private|ltd|limited|llp|inc|india|co|company|corporation|corp|group|technologies|technology|services|solutions|the|and|bank)\\b\\.?', re.I)

def norm_name(name: str) -> str:
    return re.sub('[^a-z0-9]+', ' ', SUFFIX.sub(' ', (name or '').lower().replace('&', ' and '))).strip()

def slugs(name: str) -> List[str]:
    raw = re.sub('\\([^)]*\\)', ' ', name or '').lower().replace('&', 'and')
    words = re.findall('[a-z0-9]+', raw)
    core = norm_name(name).split()
    out = []
    for cand in (''.join(core), '-'.join(core), ''.join(words), '-'.join(words)):
        if len(cand) >= 4 and cand not in out:
            out.append(cand)
    return out[:4]

def _same_company(a: str, b: str) -> bool:
    x, y = (set(norm_name(a).split()), set(norm_name(b).split()))
    if not x or not y:
        return False
    return x == y or norm_name(a).replace(' ', '') == norm_name(b).replace(' ', '') or (len(x & y) / len(x | y) >= 0.5 and len(x & y) >= 1 and (max((len(w) for w in x & y)) >= 4))

def profile_companies(profile_md: str) -> List[str]:
    m = re.search('Discovery sources[^:\\n]*:\\s*(?:[^,\\n]*campus recruiters,\\s*plus\\s*)?(.+)', profile_md)
    if not m:
        return []
    return [c.strip() for c in re.split(',\\s*', m.group(1)) if c.strip()]

def placement_companies(xlsx: Path) -> List[Dict]:
    from openpyxl import load_workbook
    wb = load_workbook(str(xlsx), read_only=True, data_only=False)
    if 'Companies' not in wb.sheetnames:
        raise ValueError("the workbook has no 'Companies' sheet")
    rows = list(wb['Companies'].iter_rows(values_only=True))
    head = [str(h or '').strip() for h in rows[0]]
    col = {h: i for i, h in enumerate(head)}
    out = []
    for r in rows[1:]:
        name = str(r[col['Company']] or '').strip()
        if not name:
            continue
        get = lambda k: str(r[col[k]]).strip() if k in col and r[col[k]] is not None else None
        aliases = [a.strip() for a in (get('Names used on Superset') or '').split(';') if a.strip() and a.strip() != name]
        out.append({'name': name, 'aliases': aliases, 'sector': get('Sector'), 'sub_sector': get('Sub-sector'), 'company_type': get('Company type'), 'cities': get('Cities'), 'roles_offered': get('Roles offered')})
    return out

def upsert_company(conn: sqlite3.Connection, c: Dict, source: str) -> Tuple[int, bool]:
    now = utcnow()
    row = conn.execute('SELECT * FROM companies WHERE name = ? COLLATE NOCASE', (c['name'],)).fetchone()
    if row is None:
        for r in conn.execute('SELECT * FROM companies'):
            if _same_company(r['name'], c['name']) or c['name'].lower() in [a.lower() for a in json.loads(r['aliases'])]:
                row = r
                break
    if row:
        aliases = json.loads(row['aliases'])
        for a in [c['name']] + list(c.get('aliases') or []):
            if a != row['name'] and a not in aliases:
                aliases.append(a)
        conn.execute('UPDATE companies SET aliases = ?, sector = COALESCE(sector, ?), sub_sector = COALESCE(sub_sector, ?), company_type = COALESCE(company_type, ?), cities = COALESCE(cities, ?), roles_offered = COALESCE(roles_offered, ?), updated_at = ? WHERE id = ?', (json.dumps(aliases, ensure_ascii=False), c.get('sector'), c.get('sub_sector'), c.get('company_type'), c.get('cities'), c.get('roles_offered'), now, row['id']))
        return (row['id'], False)
    cid = conn.execute('INSERT INTO companies (name, aliases, sector, sub_sector, company_type, cities, roles_offered, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)', (c['name'], json.dumps(c.get('aliases') or [], ensure_ascii=False), c.get('sector'), c.get('sub_sector'), c.get('company_type'), c.get('cities'), c.get('roles_offered'), source, now, now)).lastrowid
    return (cid, True)

def apply_seed(conn: sqlite3.Connection, seed_path: Path) -> int:
    if not seed_path.exists():
        return 0
    data = yaml.safe_load(seed_path.read_text(encoding='utf-8')) or {}
    n = 0
    for s in data.get('companies') or []:
        cid, _new = upsert_company(conn, {'name': s['name'], 'aliases': s.get('aliases') or []}, 'profile')
        row = conn.execute('SELECT detected_by FROM companies WHERE id = ?', (cid,)).fetchone()
        if row['detected_by'] == 'me':
            continue
        conn.execute("UPDATE companies SET ats = ?, board = ?, careers_url = ?, detected_by = 'seed', status = CASE WHEN ats = ? AND COALESCE(board, '') = COALESCE(?, '') THEN status ELSE 'unchecked' END, updated_at = ? WHERE id = ?", (s.get('ats', 'html' if s.get('careers_url') else 'unknown'), s.get('board'), s.get('careers_url'), s.get('ats'), s.get('board'), utcnow(), cid))
        n += 1
    return n

def import_companies(conn: sqlite3.Connection, cfg: Config, xlsx: Optional[Path]=None, actor: str='me') -> Dict:
    out = {'placements': 0, 'profile': 0, 'new': 0, 'seeded': 0}
    with conn:
        if xlsx:
            for c in placement_companies(xlsx):
                _id, new = upsert_company(conn, c, 'placements')
                out['placements'] += 1
                out['new'] += new
        for name in profile_companies(cfg.profile_md.read_text(encoding='utf-8')):
            _id, new = upsert_company(conn, {'name': name.replace('/', ' / ')}, 'profile')
            out['profile'] += 1
            out['new'] += new
        out['seeded'] = apply_seed(conn, cfg.resolve(cfg.paths.companies_seed))
        audit.log(conn, actor, 'companies.import', details=out)
    return out

def detect(client: PoliteClient, company: Dict) -> Optional[Tuple[str, str, Optional[str], str]]:
    if company.get('careers_url'):
        try:
            page = client.get_text(company['careers_url'])
            links = ats_links(page)
            if links:
                kind, v = links[0]
                return (kind, '' if kind == 'workday' else v, v if kind == 'workday' else company['careers_url'], 'careers page link')
        except FeedError:
            pass
    for s in slugs(company['name']):
        name = greenhouse_name(client, s)
        if name and _same_company(name, company['name']):
            return ('greenhouse', s, None, f"greenhouse board named '{name}'")
    full = ''.join(re.findall('[a-z0-9]+', norm_name(company['name'])))
    if len(full) >= 5:
        for kind, url in (('lever', f'https://api.lever.co/v0/postings/{full}?mode=json&limit=1'), ('ashby', f'https://api.ashbyhq.com/posting-api/job-board/{full}')):
            try:
                client.get_json(url)
                return (kind, full, None, 'name match (check it)')
            except (NotFound, Blocked):
                continue
            except FeedError:
                continue
    return None

def set_feed(conn: sqlite3.Connection, company_id: int, ats: str, board: Optional[str], careers_url: Optional[str], how: str, actor: str='me') -> None:
    with conn:
        conn.execute("UPDATE companies SET ats = ?, board = ?, careers_url = ?, detected_by = ?, status = 'unchecked', last_error = NULL, updated_at = ? WHERE id = ?", (ats, board or None, careers_url or None, how, utcnow(), company_id))
        audit.log(conn, actor, 'company.feed', 'company', company_id, {'ats': ats, 'board': board, 'careers_url': careers_url, 'how': how})
