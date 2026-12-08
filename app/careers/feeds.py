from __future__ import annotations
import datetime as dt
import html as html_lib
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from ..capture import _ld_location, _ld_postings, _ld_salary, _text_of
from .http import FeedError, NotFound, PoliteClient
MAX_JD = 50000

@dataclass
class Posting:
    ats_id: str
    title: str
    url: str
    location: str = ''
    apply_url: Optional[str] = None
    posted: Optional[str] = None
    jd_text: str = ''
    remote: bool = False
    salary_text: str = ''
    extra: Dict = field(default_factory=dict)

def _plain(html_text: str) -> str:
    t = _text_of(html_text or '')
    t = re.sub('[ \\t]+', ' ', t)
    return re.sub('\\n\\s*\\n+', '\n\n', t).strip()[:MAX_JD]

def _iso(v) -> Optional[str]:
    if v in (None, ''):
        return None
    try:
        if isinstance(v, (int, float)):
            return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).isoformat(timespec='seconds')
        s = str(v).strip().replace('Z', '+00:00')
        d = dt.datetime.fromisoformat(s) if 'T' in s else dt.datetime.fromisoformat(s[:10] + 'T00:00:00+00:00')
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc).isoformat(timespec='seconds')
    except ValueError:
        return None

def greenhouse_apply_url(board: str, job_id) -> Optional[str]:
    return f'https://boards.greenhouse.io/embed/job_app?for={board}&token={job_id}' if board and job_id else None

def greenhouse(client: PoliteClient, board: str, keep: Optional[Callable[[str], bool]]=None, max_details: int=30, **_) -> List[Posting]:
    data = client.get_json(f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs')
    out, details = ([], 0)
    for j in data.get('jobs', []):
        p = Posting(ats_id=str(j.get('id')), title=(j.get('title') or '').strip(), url=j.get('absolute_url') or '', apply_url=greenhouse_apply_url(board, j.get('id')) or j.get('absolute_url'), location=((j.get('location') or {}).get('name') or '').strip(), posted=_iso(j.get('first_published') or j.get('updated_at')))
        if (keep is None or keep(p.title)) and details < max_details:
            try:
                d = client.get_json(f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{p.ats_id}')
                details += 1
                p.jd_text = _plain(html_lib.unescape(d.get('content') or ''))
            except FeedError:
                pass
        out.append(p)
    return out

def greenhouse_name(client: PoliteClient, board: str) -> Optional[str]:
    try:
        return (client.get_json(f'https://boards-api.greenhouse.io/v1/boards/{board}') or {}).get('name')
    except NotFound:
        return None

def lever(client: PoliteClient, board: str, **_) -> List[Posting]:
    data = client.get_json(f'https://api.lever.co/v0/postings/{board}?mode=json')
    out = []
    for j in data if isinstance(data, list) else []:
        cat = j.get('categories') or {}
        locs = [cat.get('location')] + list(cat.get('allLocations') or [])
        jd = '\n\n'.join((x for x in [j.get('descriptionPlain') or '', *[(l.get('text') or '') + '\n' + _plain(l.get('content') or '') for l in j.get('lists') or []], j.get('additionalPlain') or ''] if x))
        sal = j.get('salaryRange') or {}
        out.append(Posting(ats_id=str(j.get('id')), title=(j.get('text') or '').strip(), url=j.get('hostedUrl') or '', apply_url=j.get('applyUrl') or j.get('hostedUrl'), location=' / '.join(dict.fromkeys((l for l in locs if l))), posted=_iso(j.get('createdAt')), jd_text=jd[:MAX_JD], remote=j.get('workplaceType') == 'remote', salary_text=f'{sal.get('currency', '')} {sal.get('min')}–{sal.get('max')} {sal.get('interval', '')}'.strip() if sal.get('min') else ''))
    return out

def ashby(client: PoliteClient, board: str, **_) -> List[Posting]:
    data = client.get_json(f'https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true')
    out = []
    for j in data.get('jobs', []) if isinstance(data, dict) else []:
        if j.get('isListed') is False:
            continue
        locs = [j.get('location')] + [(s or {}).get('location') for s in j.get('secondaryLocations') or []]
        comp = (j.get('compensation') or {}).get('compensationTierSummary') or ''
        out.append(Posting(ats_id=str(j.get('id')), title=(j.get('title') or '').strip(), url=j.get('jobUrl') or '', apply_url=j.get('applyUrl') or j.get('jobUrl'), location=' / '.join(dict.fromkeys((l for l in locs if l))), posted=_iso(j.get('publishedAt')), jd_text=(j.get('descriptionPlain') or _plain(j.get('descriptionHtml')))[:MAX_JD], remote=bool(j.get('isRemote')), salary_text=comp))
    return out
_LOCALE = re.compile('^[a-z]{2}-[A-Z]{2}$')

def workday_parts(url: str) -> Tuple[str, str, str]:
    p = urlsplit(url)
    if 'myworkdayjobs.com' not in p.netloc:
        raise FeedError('not a myworkdayjobs.com link')
    parts = [x for x in p.path.split('/') if x and (not _LOCALE.match(x))]
    if not parts:
        raise FeedError('the Workday link has no career-site name in it')
    return (p.netloc, p.netloc.split('.')[0], parts[0])

def _workday_posted(text: str, now: dt.datetime) -> Optional[str]:
    t = (text or '').lower()
    if 'today' in t:
        days = 0
    elif 'yesterday' in t:
        days = 1
    else:
        m = re.search('(\\d+)\\+?\\s*day', t)
        if not m:
            return None
        days = int(m.group(1))
    return (now - dt.timedelta(days=days)).replace(microsecond=0).isoformat()

def workday(client: PoliteClient, board: str='', careers_url: str='', searches: List[str]=(), keep: Optional[Callable[[str], bool]]=None, max_details: int=30, **_) -> List[Posting]:
    host, tenant, site = workday_parts(careers_url)
    base = f'https://{host}/wday/cxs/{tenant}/{site}'
    now = dt.datetime.now(dt.timezone.utc)
    seen: Dict[str, Dict] = {}
    for q in list(searches) or ['']:
        for offset in (0, 20):
            data = client.post_json(f'{base}/jobs', {'appliedFacets': {}, 'limit': 20, 'offset': offset, 'searchText': q})
            items = data.get('jobPostings') or []
            for it in items:
                path = it.get('externalPath')
                if path and path not in seen:
                    seen[path] = it
            if len(items) < 20:
                break
    out: List[Posting] = []
    details = 0
    for path, it in seen.items():
        title = (it.get('title') or '').strip()
        p = Posting(ats_id=path.rsplit('_', 1)[-1] if '_' in path else path, title=title, url=f'https://{host}/{site}{path}', apply_url=f'https://{host}/{site}{path}', location=it.get('locationsText') or '', posted=_workday_posted(it.get('postedOn') or '', now))
        if (keep is None or keep(title)) and details < max_details:
            try:
                info = (client.get_json(f'{base}{path}') or {}).get('jobPostingInfo') or {}
                details += 1
                p.jd_text = _plain(info.get('jobDescription') or '')
                p.location = info.get('location') or p.location
                if info.get('additionalLocations'):
                    p.location = ' / '.join([p.location] + list(info['additionalLocations']))
                p.posted = _iso(info.get('startDate')) or p.posted
                p.url = info.get('externalUrl') or p.url
                p.apply_url = p.url
                p.remote = 'remote' in (info.get('remoteType') or '').lower()
            except FeedError:
                pass
        out.append(p)
    return out
ATS_LINKS = [('greenhouse', re.compile('(?:boards|job-boards)(?:\\.eu)?\\.greenhouse\\.io/(?:embed/job_board\\?for=)?([A-Za-z0-9_-]+)')), ('greenhouse', re.compile('boards-api\\.greenhouse\\.io/v1/boards/([A-Za-z0-9_-]+)')), ('lever', re.compile('jobs\\.lever\\.co/([A-Za-z0-9_.-]+)')), ('ashby', re.compile('jobs\\.ashbyhq\\.com/([A-Za-z0-9_.%-]+)')), ('workday', re.compile('(https://[a-z0-9-]+\\.wd\\d+\\.myworkdayjobs\\.com/(?:[a-z]{2}-[A-Z]{2}/)?[A-Za-z0-9_-]+)'))]
ROLE_LINK = re.compile('\\b(job|jobs|career|opening|position|vacanc|apply|role)\\b', re.I)

def ats_links(page_html: str) -> List[Tuple[str, str]]:
    found = []
    for kind, rx in ATS_LINKS:
        for m in rx.finditer(page_html or ''):
            v = m.group(1).rstrip('/')
            if kind == 'greenhouse' and v.lower() in ('embed', 'v1', 'jobs'):
                continue
            if (kind, v) not in found:
                found.append((kind, v))
    return found

def _ld_to_posting(d: Dict, url: str) -> Posting:
    return Posting(ats_id=str(d.get('identifier', {}).get('value') if isinstance(d.get('identifier'), dict) else d.get('identifier') or url), title=str(d.get('title') or '').strip(), url=d.get('url') or url, apply_url=d.get('url') or url, location=_ld_location(d), posted=_iso(d.get('datePosted')), jd_text=_plain(d.get('description') or ''), salary_text=_ld_salary(d), remote=d.get('jobLocationType') == 'TELECOMMUTE')

def careers_page(client: PoliteClient, careers_url: str, keep: Optional[Callable[[str], bool]]=None, max_details: int=30, **_) -> List[Posting]:
    page = client.get_text(careers_url)
    soup = BeautifulSoup(page, 'html.parser')
    out = [_ld_to_posting(d, careers_url) for d in _ld_postings(soup)]
    seen = {p.url for p in out}
    host = urlsplit(careers_url).netloc
    links = []
    for a in soup.find_all('a', href=True):
        text = a.get_text(' ', strip=True)
        href = urljoin(careers_url, a['href'])
        if urlsplit(href).netloc != host or href in seen or href.rstrip('/') == careers_url.rstrip('/'):
            continue
        if text and (keep(text) if keep else False) and ROLE_LINK.search(href):
            links.append((text, href))
            seen.add(href)
    for text, href in links[:max_details]:
        try:
            sub = BeautifulSoup(client.get_text(href), 'html.parser')
        except FeedError:
            continue
        lds = _ld_postings(sub)
        if lds:
            out.append(_ld_to_posting(lds[0], href))
        else:
            main = sub.find('main') or sub.find('article') or sub.body or sub
            for t in main(['script', 'style', 'nav', 'footer', 'header']):
                t.decompose()
            out.append(Posting(ats_id=href, title=text[:120], url=href, apply_url=href, jd_text=_plain(str(main))))
    return out
READERS = {'greenhouse': greenhouse, 'lever': lever, 'ashby': ashby, 'workday': workday, 'html': careers_page}
