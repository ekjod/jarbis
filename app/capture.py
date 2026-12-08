from __future__ import annotations
import datetime as dt
import html as html_lib
import json
import re
import secrets
import sqlite3
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from . import __version__, audit
from .config import Config
from .db import utcnow
from .discovery import dedupe_key
from .links import clean_url, has_sensitive_params, is_action_link, site_job_key, unwrap_redirect
from .mail.parsers import JobCard, _apply_email, _experience, _set_mode
NEVER_FETCH = re.compile('(^|\\.)(linkedin\\.com|naukri\\.com|iimjobs\\.com|lnkd\\.in)$', re.I)
USER_AGENT = f'JobAssistant/{__version__} (personal job-search tool; fetches one page when asked)'
MAX_BYTES = 2000000
MAX_TEXT = 50000
SITE_BY_HOST = [('linkedin', 'linkedin\\.com|lnkd\\.in'), ('naukri', 'naukri\\.com'), ('iimjobs', 'iimjobs\\.com'), ('indeed', 'indeed\\.(com|co\\.in)'), ('internshala', 'internshala\\.com'), ('instahyre', 'instahyre\\.com'), ('hirist', 'hirist\\.(tech|com)'), ('foundit', 'foundit\\.in'), ('shine', 'shine\\.com'), ('google_form', 'docs\\.google\\.com/forms|forms\\.gle'), ('greenhouse', 'greenhouse\\.io'), ('lever', 'lever\\.co'), ('ashby', 'ashbyhq\\.com'), ('workday', 'myworkdayjobs\\.com|workday\\.com')]
APPLY_METHOD = {'google_form': 'google_form', 'greenhouse': 'greenhouse', 'lever': 'lever', 'workday': 'workday', 'ashby': 'other_ats', 'linkedin': 'linkedin', 'naukri': 'naukri'}

class CaptureError(Exception):
    pass

@dataclass
class Extracted:
    role_title: str = ''
    company: str = ''
    location: str = ''
    work_mode: str = ''
    experience_text: str = ''
    salary_text: str = ''
    apply_email: str = ''
    apply_url: str = ''
    source_url: str = ''
    posted: str = ''
    jd_text: str = ''
    platform: str = 'capture'
    how: List[str] = field(default_factory=list)

def capture_token(cfg: Config) -> str:
    path = Path(cfg.resolve('secrets/capture_token.txt'))
    if path.is_file() and path.read_text().strip():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    path.write_text(tok + '\n', encoding='utf-8')
    try:
        path.chmod(384)
    except OSError:
        pass
    return tok

def bookmarklet(cfg: Config) -> str:
    base = f'http://{cfg.server.host}:{cfg.server.port}'
    js = f"(()=>{{const s=String(window.getSelection()||'').trim();const t=(s||document.body.innerText||'').slice(0,8000);window.open('{base}/capture?token={capture_token(cfg)}&url='+encodeURIComponent(location.href)+'&title='+encodeURIComponent(document.title)+'&text='+encodeURIComponent(t),'_blank')}})()"
    return 'javascript:' + js
FORM_SITES = ('google_form', 'greenhouse', 'lever', 'workday', 'ashby')
_LINK = re.compile('https?://[^\\s<>()\\[\\]\\"\']+', re.I)

def form_link(text: str) -> str:
    for m in _LINK.finditer(text or ''):
        u = m.group(0).rstrip('.,;:!?')
        if site_of(u) in FORM_SITES:
            return u
    return ''

def site_of(url: str) -> str:
    u = (url or '').lower()
    for name, rx in SITE_BY_HOST:
        if re.search('(^|[/.])(' + rx + ')', urlsplit(u).netloc + urlsplit(u).path):
            return name
    return 'company' if u.startswith(('http://', 'https://')) else 'capture'

def may_fetch(url: str) -> Tuple[bool, str]:
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return (False, "That isn't a web address.")
    host = parts.hostname or ''
    if NEVER_FETCH.search(host):
        return (False, "The assistant never opens LinkedIn, Naukri or iimjobs. Paste the post's text below, or use the bookmarklet on the page you're viewing.")
    if host in ('localhost', '127.0.0.1', '::1') or host.endswith('.local'):
        return (False, "That's an address on this computer.")
    return (True, '')

def _robots_ok(url: str, client) -> bool:
    parts = urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    try:
        r = client.get(f'{parts.scheme}://{parts.netloc}/robots.txt', timeout=10)
        if r.status_code >= 400:
            return True
        rp.parse(r.text.splitlines())
        return rp.can_fetch(USER_AGENT, url)
    except Exception:
        return True

def fetch_page(url: str, client=None) -> Tuple[str, str]:
    import httpx
    ok, why = may_fetch(url)
    if not ok:
        raise CaptureError(why)
    own = client is None
    client = client or httpx.Client(headers={'User-Agent': USER_AGENT}, follow_redirects=True, timeout=20)
    try:
        if not _robots_ok(url, client):
            raise CaptureError('That site asks tools not to read this page (robots.txt). Paste the text instead.')
        with client.stream('GET', url) as r:
            if (urlsplit(str(r.url)).hostname or '').endswith('accounts.google.com'):
                raise CaptureError("That page needs a Google sign-in, so the assistant can't read it. Paste its text.")
            ok, why = may_fetch(str(r.url))
            if not ok:
                raise CaptureError(why)
            if r.status_code >= 400:
                raise CaptureError(f'The page answered {r.status_code}. Paste the text instead.')
            ctype = r.headers.get('content-type', '')
            if 'html' not in ctype and 'text' not in ctype:
                raise CaptureError("That link isn't a web page (it may be a file). Paste the text instead.")
            body, size = ([], 0)
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    break
                body.append(chunk)
            return (str(r.url), b''.join(body).decode(r.encoding or 'utf-8', errors='replace'))
    except CaptureError:
        raise
    except Exception as exc:
        raise CaptureError(f"Couldn't open the page ({type(exc).__name__}). Paste the text instead.") from exc
    finally:
        if own:
            client.close()

def _ld_postings(soup: BeautifulSoup) -> List[Dict]:
    out = []
    for tag in soup.find_all('script', type=re.compile('ld\\+json', re.I)):
        try:
            data = json.loads(tag.string or tag.get_text() or '')
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if '@graph' in d:
                    stack.extend(d['@graph'] if isinstance(d['@graph'], list) else [d['@graph']])
                t = d.get('@type')
                if t == 'JobPosting' or (isinstance(t, list) and 'JobPosting' in t):
                    out.append(d)
            elif isinstance(d, list):
                stack.extend(d)
    return out

def _text_of(html_text: str) -> str:
    return BeautifulSoup(html_lib.unescape(html_text or ''), 'html.parser').get_text('\n')

def _ld_location(d: Dict) -> str:
    locs = d.get('jobLocation') or []
    locs = locs if isinstance(locs, list) else [locs]
    names = []
    for l in locs:
        a = (l or {}).get('address') if isinstance(l, dict) else None
        if isinstance(a, dict):
            names.append(', '.join((x for x in (a.get('addressLocality'), a.get('addressRegion')) if x)) or a.get('addressCountry', ''))
        elif isinstance(a, str):
            names.append(a)
    if d.get('jobLocationType') == 'TELECOMMUTE':
        names.append('Remote')
    return ' / '.join(dict.fromkeys((n for n in names if n)))

def _ld_salary(d: Dict) -> str:
    s = d.get('baseSalary')
    if not isinstance(s, dict):
        return ''
    v = s.get('value') or {}
    cur = s.get('currency', '')
    if isinstance(v, dict):
        lo, hi, unit = (v.get('minValue'), v.get('maxValue'), v.get('unitText', ''))
        if lo or hi:
            return f'{cur} {lo or ''}–{hi or ''} {unit}'.replace(' –', ' ').strip(' –')
        if v.get('value'):
            return f'{cur} {v['value']} {unit}'.strip()
    return ''

def _clean_lines(text: str) -> List[str]:
    return [re.sub('\\s+', ' ', l).strip() for l in (text or '').splitlines() if l.strip()]
_LABEL = re.compile('^(job title|title|position|role|designation|company|organi[sz]ation|employer|location|job location|work location|experience|exp|salary|ctc|compensation|package)\\s*[:\\-–]\\s*(.+)$', re.I)
_CITY = re.compile('\\b(mumbai|navi mumbai|thane|pune|gurugram|gurgaon|delhi|new delhi|noida|ncr|bengaluru|bangalore|hyderabad|chennai|kolkata|ahmedabad|jaipur|chandigarh|lucknow|indore|kochi|remote|hybrid)\\b', re.I)
_SALARY = re.compile('(₹|rs\\.?|inr)\\s?[\\d,.]+(\\s?(-|–|to)\\s?(₹|rs\\.?|inr)?\\s?[\\d,.]+)?\\s?(lpa|lakhs?|lacs?|per annum|p\\.a\\.|/year|a year|per month|/month)?|[\\d.]+\\s?(-|–|to)\\s?[\\d.]+\\s?(lpa|lakhs?|lacs?)', re.I)
_HIRING = re.compile('^(.{2,60}?) is hiring(?: for| a| an)? (.{3,90})$', re.I)
_TITLE_DASH = re.compile('^(.{3,90}?)\\s+[-–|@]\\s+(.{2,60}?)(\\s+[-–|]\\s+.*)?$')

def extract_text(text: str, page_title: str='', url: str='') -> Extracted:
    e = Extracted(source_url=url)
    lines = _clean_lines(text)
    for l in lines[:80]:
        m = _LABEL.match(l)
        if not m:
            continue
        key, val = (m.group(1).lower(), m.group(2).strip())
        if key in ('job title', 'title', 'position', 'role', 'designation') and (not e.role_title):
            e.role_title, _ = (val[:120], e.how.append(f"title from '{l[:60]}'"))
        elif key in ('company', 'organisation', 'organization', 'employer') and (not e.company):
            e.company, _ = (val[:100], e.how.append(f"company from '{l[:60]}'"))
        elif 'location' in key and (not e.location):
            e.location, _ = (val[:100], e.how.append(f"location from '{l[:60]}'"))
        elif key in ('experience', 'exp') and (not e.experience_text):
            e.experience_text = val[:60]
        elif key in ('salary', 'ctc', 'compensation', 'package') and (not e.salary_text):
            e.salary_text = val[:80]
    for l in [page_title] + lines[:5]:
        m = _HIRING.match(l or '')
        if m and (not (e.role_title and e.company)):
            e.company = e.company or m.group(1).strip()
            e.role_title = e.role_title or m.group(2).strip(' .!')
            e.how.append(f"title and company from '{l[:70]}'")
    if (not e.role_title or not e.company) and page_title:
        m = _TITLE_DASH.match(page_title.strip())
        if m:
            e.role_title = e.role_title or m.group(1).strip()
            e.company = e.company or re.sub('\\s*(careers|jobs|job board)\\s*$', '', m.group(2).strip(), flags=re.I)
            e.how.append(f"title and company from the page title '{page_title[:70]}'")
    if not e.role_title and lines:
        e.role_title = lines[0][:120]
        e.how.append('title from the first line (check it)')
    blob = '\n'.join(lines)
    if not e.location:
        m = _CITY.search(blob)
        if m:
            e.location = m.group(0).title()
            e.how.append(f"location: '{m.group(0)}' appears in the post")
    if not e.experience_text:
        exp = _experience(blob)
        e.experience_text = exp[0] or ''
    if not e.salary_text:
        m = _SALARY.search(blob)
        e.salary_text = m.group(0).strip() if m else ''
    card = JobCard(site='capture', title=e.role_title, company=e.company or None, url='', location=e.location or None)
    _set_mode(card, blob[:3000])
    e.work_mode = card.work_mode or ''
    e.apply_email = _apply_email(blob) or ''
    e.apply_url = e.apply_url or form_link(blob)
    if e.apply_email:
        e.how.append('apply address written in the post')
    e.jd_text = blob[:MAX_TEXT]
    return e

def extract_html(html_text: str, url: str) -> Extracted:
    soup = BeautifulSoup(html_text or '', 'html.parser')
    postings = _ld_postings(soup)
    page_title = soup.title.get_text(' ', strip=True) if soup.title else ''
    if postings:
        d = postings[0]
        org = d.get('hiringOrganization')
        e = Extracted(source_url=url, role_title=str(d.get('title') or '')[:120], company=str(org.get('name') if isinstance(org, dict) else org or '')[:100], location=_ld_location(d), salary_text=_ld_salary(d), posted=str(d.get('datePosted') or '')[:25], jd_text=_text_of(d.get('description') or '')[:MAX_TEXT])
        e.how.append("read from the page's own job data (schema.org JobPosting)")
        exp = _experience(e.jd_text)
        e.experience_text = exp[0] or ''
        card = JobCard(site='capture', title=e.role_title, company=e.company, url='', location=e.location)
        _set_mode(card, (e.location or '') + ' ' + e.jd_text[:2000])
        e.work_mode = card.work_mode or ''
        e.apply_email = _apply_email(e.jd_text) or ''
        return e
    for t in soup(['script', 'style', 'noscript', 'svg', 'nav', 'footer', 'header']):
        t.decompose()
    if 'docs.google.com/forms' in url:
        heading = page_title.replace(' - Google Forms', '').strip()
        meta = soup.find('meta', attrs={'property': 'og:description'}) or soup.find('meta', attrs={'name': 'description'})
        desc = (meta.get('content') if meta else '') or ''
        e = extract_text(desc, page_title=heading, url=url)
        if not (e.role_title and e.company):
            m = _TITLE_DASH.match(heading)
            if m:
                e.role_title, e.company = (m.group(1).strip(), m.group(2).strip())
        e.how.insert(0, 'a Google Form: title and description read from the form')
        return e
    main = soup.find('main') or soup.find('article') or soup.body or soup
    return extract_text(main.get_text('\n'), page_title=page_title, url=url)

def new_capture(conn: sqlite3.Connection, cfg: Config, *, kind: str, url: str='', title: str='', text: str='', fetch: bool=True, http_client=None) -> int:
    url = (url or '').strip()
    text = (text or '').strip()
    if not url and re.fullmatch('https?://\\S+', text):
        url, text = (text, '')
    if not url and (not text):
        raise CaptureError("Paste a link or the post's text.")
    if url:
        url = unwrap_redirect(url)
    note = ''
    if url and (not text) and fetch:
        try:
            final, page = fetch_page(url, http_client)
            e = extract_html(page, final)
            url = final
        except CaptureError as exc:
            e, note = (Extracted(source_url=url), str(exc))
    else:
        e = extract_text(text, page_title=title, url=url)
    from . import ai_assist as AIA
    if (text or e.jd_text) and AIA.usable(conn, cfg, 'inbox_posts'):
        got = AIA.read_post(conn, cfg, text or e.jd_text)
        if got:
            AIA.merge_post(e, got)
    e.platform = site_of(url) if url else 'capture'
    if url and e.platform in ('google_form', 'greenhouse', 'lever', 'workday', 'ashby', 'company'):
        e.apply_url = url
    with conn:
        cid = conn.execute("INSERT INTO captures (kind, url, title, raw_text, extracted, note, status, created_at) VALUES (?,?,?,?,?,?, 'pending', ?)", (kind, url or None, (title or '')[:300], text[:MAX_TEXT] or None, json.dumps(asdict(e)), note or None, utcnow())).lastrowid
        audit.log(conn, 'me', 'capture.new', 'capture', cid, {'kind': kind, 'url': url, 'platform': e.platform, 'fetched': bool(url and (not text) and fetch), 'note': note})
    return cid
FIELDS = ['role_title', 'company', 'location', 'work_mode', 'experience_text', 'salary_text', 'apply_email', 'apply_url', 'source_url', 'jd_text']

def save_capture(conn: sqlite3.Connection, cfg: Config, cid: int, form: Dict[str, str], *, applied: bool=False) -> Dict:
    from .scoring import RulesError, score_jobs
    row = conn.execute('SELECT * FROM captures WHERE id = ?', (cid,)).fetchone()
    if row is None:
        raise CaptureError("That capture doesn't exist.")
    if row['status'] == 'saved':
        raise CaptureError('That capture is already saved.')
    e = json.loads(row['extracted'])
    vals = {k: (form.get(k) if form.get(k) is not None else e.get(k) or '').strip() for k in FIELDS}
    if not vals['role_title']:
        raise CaptureError('The job needs a title.')
    if not vals['company']:
        raise CaptureError('The job needs a company (the name of the employer).')
    src = vals['source_url'] or row['url'] or ''
    src = clean_url(src) if src else ''
    if src and (has_sensitive_params(src) or is_action_link(src)):
        src = ''
    platform = e.get('platform') or 'capture'
    pj = site_job_key(src)[1] if src else None
    card = JobCard(site=platform, title=vals['role_title'], company=vals['company'], url=src or f'capture:{cid}', location=vals['location'] or None, platform_job_id=pj)
    key = dedupe_key(card)
    exp_text, exp_min, exp_max = _experience(vals['experience_text']) if vals['experience_text'] else (None, None, None)
    apply_email = vals['apply_email'] or None
    form_site = site_of(vals['apply_url']) if vals['apply_url'] else None
    if apply_email:
        method = 'email'
    elif form_site in FORM_SITES:
        method = APPLY_METHOD[form_site]
    else:
        method = APPLY_METHOD.get(platform, 'company_site' if platform == 'company' else 'unknown')
    now = utcnow()
    with conn:
        existing = conn.execute('SELECT id FROM jobs WHERE dedupe_key = ?', (key,)).fetchone()
        if existing:
            job_id, merged = (existing['id'], True)
            conn.execute("UPDATE jobs SET jd_text = COALESCE(jd_text, ?), jd_status = CASE WHEN jd_text IS NULL AND ? IS NOT NULL THEN 'from_capture' ELSE jd_status END, apply_email = COALESCE(apply_email, ?), apply_url = CASE WHEN ? IN ('email', 'google_form', 'greenhouse', 'lever', 'workday', 'other_ats') THEN COALESCE(?, apply_url) ELSE COALESCE(apply_url, ?) END, apply_method = CASE WHEN ? IN ('email', 'google_form', 'greenhouse', 'lever', 'workday', 'other_ats') AND apply_method IN ('linkedin', 'naukri', 'iimjobs', 'unknown') THEN ? ELSE apply_method END, posted_before = MAX(COALESCE(posted_before, ?), ?), updated_at = ? WHERE id = ?", (vals['jd_text'] or None, vals['jd_text'] or None, apply_email, method, vals['apply_url'] or None, vals['apply_url'] or None, method, method, now, now, now, job_id))
        else:
            merged = False
            job_id = conn.execute("INSERT INTO jobs (dedupe_key, platform, platform_job_id, company, role_title, location, work_mode, experience_text, experience_min, experience_max, salary_text, source_url, apply_method, apply_url, apply_email, jd_text, jd_status, posted_before, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'new', ?, ?)", (key, platform, pj, vals['company'], vals['role_title'], vals['location'] or None, vals['work_mode'] or None, exp_text or (vals['experience_text'] or None), exp_min, exp_max, vals['salary_text'] or None, src or f'capture:{cid}', method, vals['apply_url'] or None, apply_email, vals['jd_text'] or None, 'from_capture' if vals['jd_text'] else 'not_available', now, now, now)).lastrowid
        conn.execute('INSERT OR IGNORE INTO job_sources (job_id, source, source_url, alert_email_id, evidence, seen_at) VALUES (?, ?, ?, NULL, ?, ?)', (job_id, f'{row['kind']}_capture', src or f'capture:{cid}', '; '.join(e.get('how') or [])[:400], now))
        conn.execute("UPDATE captures SET status = 'saved', job_id = ? WHERE id = ?", (job_id, cid))
        audit.log(conn, 'me', 'capture.saved', 'job', job_id, {'capture_id': cid, 'merged': merged, 'key': key})
    try:
        score_jobs(conn, cfg, only_unscored=True, actor='me')
    except RulesError:
        pass
    app_id = None
    if applied:
        app_id = record_applied(conn, job_id, method if method != 'unknown' else platform)
    job = dict(conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone())
    return {'job_id': job_id, 'merged': merged, 'application_id': app_id, 'job': job}

def record_applied(conn: sqlite3.Connection, job_id: int, method: str) -> Optional[int]:
    job = conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
    if conn.execute('SELECT 1 FROM applications WHERE company_role = ?', (job['dedupe_key'],)).fetchone():
        return None
    now = utcnow()
    with conn:
        aid = conn.execute("INSERT INTO applications (job_id, company_role, method, state, test_mode, sent_at, note, created_at, updated_at) VALUES (?, ?, ?, 'submitted', 0, ?, 'applied by you', ?, ?)", (job_id, job['dedupe_key'], method, now, now, now)).lastrowid
        conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (now, job_id))
        audit.log(conn, 'me', 'application.recorded', 'application', aid, {'job_id': job_id, 'method': method})
    return aid

def discard_capture(conn: sqlite3.Connection, cid: int) -> None:
    with conn:
        conn.execute("UPDATE captures SET status = 'discarded' WHERE id = ? AND status = 'pending'", (cid,))
_REL = re.compile('(?<![\\w.])(\\d{1,2})\\s?(m|min|mins|h|hr|hrs|d|w|mo|yr)\\b\\s*[•·]', re.I)
_AGO = re.compile('\\b(\\d{1,2}|an?|one)\\s+(minute|hour|day|week|month)s?\\s+ago\\b', re.I)
_WA = re.compile('\\[\\d{1,2}:\\d{2}(?:\\s?[ap]\\.?m\\.?)?,\\s?(\\d{1,2})/(\\d{1,2})/(\\d{2,4})\\]', re.I)
_POSTED_ON = re.compile('(?:posted|date posted|published)\\s*(?:on|:)?\\s*(\\d{1,2}(?:st|nd|rd|th)?\\s+[A-Za-z]{3,9},?\\s+\\d{4}|[A-Za-z]{3,9}\\s+\\d{1,2},?\\s+\\d{4}|\\d{4}-\\d{2}-\\d{2}|\\d{1,2}[/.-]\\d{1,2}[/.-]\\d{2,4})', re.I)
_UNIT_DAYS = {'m': 0, 'min': 0, 'mins': 0, 'minute': 0, 'h': 0, 'hr': 0, 'hrs': 0, 'hour': 0, 'd': 1, 'day': 1, 'w': 7, 'week': 7, 'mo': 30, 'month': 30, 'yr': 365}

def _abs_date(s: str) -> Optional[dt.date]:
    s = re.sub('(\\d)(st|nd|rd|th)', '\\1', s.strip()).replace(',', '')
    for fmt in ('%d %b %Y', '%d %B %Y', '%b %d %Y', '%B %d %Y', '%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%d/%m/%y', '%d-%m-%y'):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None

def posted_date(text: str, today: Optional[dt.date]=None) -> Tuple[str, str]:
    today = today or dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    head = (text or '')[:600]
    m = _REL.search(head)
    if m:
        n, unit = (int(m.group(1)), m.group(2).lower())
        return ((today - dt.timedelta(days=n * _UNIT_DAYS.get(unit, 0))).isoformat(), f"'{m.group(0).strip()}' (LinkedIn)")
    m = _AGO.search(head)
    if m:
        n = 1 if m.group(1).lower() in ('a', 'an', 'one') else int(m.group(1))
        return ((today - dt.timedelta(days=n * _UNIT_DAYS[m.group(2).lower()])).isoformat(), f"'{m.group(0)}'")
    m = _WA.search(text or '')
    if m:
        d, mo, y = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        try:
            return (dt.date(y + 2000 if y < 100 else y, mo, d).isoformat(), f"WhatsApp time '{m.group(0)}'")
        except ValueError:
            pass
    m = _POSTED_ON.search(text or '')
    if m:
        got = _abs_date(m.group(1))
        if got:
            return (got.isoformat(), f"'{m.group(0)[:40]}'")
    return ('', '')

def emails_in(text: str) -> List[str]:
    from .mail.parsers import _EMAIL_ADDR, _PLATFORM_MAIL
    out: List[str] = []
    for m in _EMAIL_ADDR.finditer(text or ''):
        a = m.group(0).strip('.').lower()
        if not _PLATFORM_MAIL.search(a) and a not in out:
            out.append(a)
    return out

def _evidence(text: str, address: str) -> str:
    from .emails import address_evidence
    return address_evidence(text, address) if address else ''

def ext_preview(conn: sqlite3.Connection, cfg: Config, cid: int) -> Dict:
    from .emails import post_instructions
    row = conn.execute('SELECT * FROM captures WHERE id = ?', (cid,)).fetchone()
    if row is None:
        raise CaptureError("That capture doesn't exist.")
    e = json.loads(row['extracted'])
    text = row['raw_text'] or ''
    found = emails_in(text)
    email_addr = e.get('apply_email') or (found[0] if found else '')
    posted, posted_how = posted_date(text)
    ins = post_instructions(text, e.get('role_title') or '', e.get('company') or '', '', cfg.person)
    notes = list(ins.get('followed') or []) + list(ins.get('unresolved') or [])
    if len(found) > 1:
        notes.append(f'{len(found)} addresses are written in the post: pick the one to send to')
    return {'capture_id': cid, 'platform': e.get('platform'), 'url': row['url'], 'emails_found': found, 'fields': {'company': e.get('company') or '', 'role_title': e.get('role_title') or '', 'location': e.get('location') or '', 'apply_email': email_addr, 'posted': posted, 'experience_text': e.get('experience_text') or '', 'salary_text': e.get('salary_text') or '', 'work_mode': e.get('work_mode') or ''}, 'evidence': _evidence(text, email_addr), 'subject': ins.get('subject') or '', 'subject_add': ins.get('subject_add') or '', 'posted_how': posted_how, 'notes': notes, 'duplicate': find_duplicate(conn, e.get('company') or '', e.get('role_title') or '', e.get('location') or '')}

def find_duplicate(conn: sqlite3.Connection, company: str, role: str, location: str) -> Optional[Dict]:
    if not company or not role:
        return None
    key = dedupe_key(JobCard(site='capture', title=role, company=company, url='', location=location or None))
    keys = {key, key.rsplit('|', 1)[0] + '|'}
    row = conn.execute(f'SELECT a.id, a.state, a.method, a.sent_at, a.created_at, j.id AS job_id, j.company, j.role_title FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.company_role IN ({','.join('?' * len(keys))}) ORDER BY a.id LIMIT 1', list(keys)).fetchone()
    return dict(row) if row else None

def ext_save(conn: sqlite3.Connection, cfg: Config, cid: int, fields: Dict[str, str], *, client_factory=None) -> Dict:
    from .emails import create_email_drafts
    from .mail.imap_client import GmailAuthError, GmailError
    row = conn.execute('SELECT * FROM captures WHERE id = ?', (cid,)).fetchone()
    if row is None:
        raise CaptureError("That capture doesn't exist.")
    text = row['raw_text'] or ''
    addr = (fields.get('apply_email') or '').strip().lower()
    if addr and addr not in emails_in(text):
        raise CaptureError(f"{addr} isn't written in the post. Only an address written in the post itself is used.")
    dup = find_duplicate(conn, (fields.get('company') or '').strip(), (fields.get('role_title') or '').strip(), (fields.get('location') or '').strip())
    if dup:
        if row['status'] == 'pending':
            discard_capture(conn, cid)
        return {'duplicate': dup, 'job_id': dup['job_id'], 'draft': None}
    form = {k: fields.get(k) for k in ('company', 'role_title', 'location', 'experience_text', 'salary_text', 'work_mode')}
    form['apply_email'] = addr
    form['jd_text'] = text
    r = save_capture(conn, cfg, cid, form)
    job_id = r['job_id']
    posted = (fields.get('posted') or '').strip()
    if re.fullmatch('\\d{4}-\\d{2}-\\d{2}', posted):
        with conn:
            conn.execute('UPDATE jobs SET posted_after = ?, posted_before = ? WHERE id = ?', (posted + 'T00:00:00+05:30', posted + 'T23:59:59+05:30', job_id))
    out: Dict = {'duplicate': None, 'job_id': job_id, 'merged': r['merged'], 'draft': None, 'draft_error': None}
    if addr:
        try:
            s = create_email_drafts(conn, cfg, job_ids=[job_id], actor='me', client_factory=client_factory)
            if s['drafted'] or s['blocked']:
                a = conn.execute('SELECT id, state, to_address, subject, cv_label, hurdle_reason FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1', (job_id,)).fetchone()
                out['draft'] = dict(a) if a else None
            elif s['skipped_cap']:
                out['draft_error'] = f"today's email cap ({s['cap']}) is reached: it's drafted at the next run"
        except (GmailAuthError, GmailError) as exc:
            out['draft_error'] = f'Gmail: {exc}'
    job = dict(conn.execute('SELECT fit_score, fit_decision, cv_label, role_family, company, role_title FROM jobs WHERE id = ?', (job_id,)).fetchone())
    out['job'] = job
    return out
