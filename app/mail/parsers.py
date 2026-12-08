from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from bs4 import BeautifulSoup, Tag
from ..links import clean_url, indeed_ad_key, is_action_link, site_job_key, unwrap_redirect
from .message import AlertEmail
SITE_PATTERNS: Dict[str, re.Pattern] = {'linkedin': re.compile('linkedin\\.com/(?:comm/)?jobs/view/\\d|linkedin\\.com/.*[?&]currentJobId=\\d', re.I), 'naukri': re.compile('naukri\\.com/(?:jd/)?job-listings-|naukri\\.com/[^\\"\'\\s]*jobid=', re.I), 'indeed': re.compile('indeed\\.[a-z.]+/(?:viewjob|rc/clk|pagead/clk|m/viewjob)[^\\"\'\\s]*jk=|indeed\\.[a-z.]+/pagead/clk', re.I), 'iimjobs': re.compile('iimjobs\\.com/j/[a-z0-9-]+-\\d+|iimjobs\\.com/one-click-apply\\?[^\\"\'\\s]*jobId=\\d+', re.I), 'internshala': re.compile('internshala\\.com/(?:(?:job|internship|jobs)/detail|appcast/job)/', re.I), 'instahyre': re.compile('instahyre\\.com/(?:job-\\d|candidate/opportunities/\\d)', re.I), 'hirist': re.compile('hirist\\.(?:tech|com)/j/', re.I), 'foundit': re.compile('foundit\\.in/job/', re.I), 'shine': re.compile('shine\\.com/jobs/', re.I)}
_NOISE = re.compile('^(apply|apply now|easy apply|view job|view jobs|view details|view all|see all( matching)? jobs?.*|see more jobs?|see jobs|new|promoted|actively recruiting|be an early applicant|early applicant|top applicant|fast growing|this company is actively hiring|apply with resume (&|and) profile|save|share|job alert|jobs? for you|recommended( for you)?|top job picks for you|why you might be a fit|more jobs|unsubscribe|learn why.*|hiring|urgently hiring|get app|get the app|scan to download|google play|app store|your job alert for .*|new jobs match your preferences\\.?|new jobs from your other alerts|jobs in .{2,40}|hi .{1,60},?.*|top jobs just for you|jobs recommended for you|your weekly career matches ready|edit alert|manage alerts:?.*|·|\\||-|•|\\d+\\s*(day|days|hour|hours|week|weeks)s?\\s*ago|just now|today|actively hiring|immediately|starts? immediately|few (hours|days) ago|posted .{1,20} ago|job|internship|apply\\s*(now)?\\s*→|learn more|view more|view more jobs|this is a bad match|easily apply|responsive employer|pays (more|a little less).*|your top pick|based on your previous jobs|may meet your preferences|hiring multiple candidates|competitive salary|sent \\d+\\s*\\w{0,6} ago)$', re.I)
_NOISE_CONTAINS = re.compile('(connection|alum\\b|alumni|applicants?\\b|school|reviewing|unsubscribe|notification|privacy|help center|you are receiving|this email was|manage alerts|©|copyright|download the app|all rights reserved|recommended for you|curated for your profile)', re.I)
_EXPERIENCE = re.compile('(\\d{1,2})(?:\\.\\d+)?\\s*(?:-|–|to)\\s*(\\d{1,2})(?:\\.\\d+)?\\s*(?:yrs?|years?)|(?<![\\d.])(\\d{1,2})\\+?\\s*(?:yrs?|years?)', re.I)
_SALARY = re.compile('(₹|\\bINR\\b|\\bRs\\.?|\\bLPA\\b|\\blakh|\\blacs?\\b|per annum|a month|a year|/month|/year|not disclosed)', re.I)
_MODE = re.compile('\\b(remote|hybrid|on-?site|work from home|wfh)\\b', re.I)
_CITY_HINT = re.compile('\\b(india|mumbai|delhi|gurugram|gurgaon|noida|bengaluru|bangalore|pune|hyderabad|chennai|kolkata|ahmedabad|jaipur|thane|navi mumbai|ncr|remote|hybrid|on-?site|region|anywhere)\\b', re.I)
_JOBBY = re.compile('\\b(hiring|job|jobs|role|roles|opening|openings|vacanc\\w*|position|requirement)\\b', re.I)
_RATING = re.compile('^\\d(\\.\\d)?$')
_SLUG_EXP = re.compile('-(\\d{1,2})-(?:to-)?(\\d{1,2})-y(?:ea)?rs(?:-|$|/|\\?)', re.I)
_URL_IN_TEXT = re.compile('https?://[^\\s<>\\"\')\\]|]+')
_SEPARATOR = re.compile('^-{5,}$')
_SYMBOLS_ONLY = re.compile('^[^0-9A-Za-z₹\\u0900-\\u097F]+$')
_EMAIL_ADDR = re.compile('[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}')
_PLATFORM_MAIL = re.compile('(no-?reply|donotreply|@(?:[a-z0-9-]+\\.)*(internshala|shine|naukri|iimjobs|indeed|linkedin|instahyre|hirist|foundit)\\.)', re.I)

@dataclass
class JobCard:
    site: str
    title: str
    url: str
    platform_job_id: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    work_mode: Optional[str] = None
    experience_text: Optional[str] = None
    experience_min: Optional[int] = None
    experience_max: Optional[int] = None
    salary_text: Optional[str] = None
    jd_text: Optional[str] = None
    apply_email: Optional[str] = None
    jd_status: Optional[str] = None
    evidence: str = ''

@dataclass
class ParseResult:
    status: str
    cards: List[JobCard] = field(default_factory=list)
    note: Optional[str] = None
    see_all_urls: List[str] = field(default_factory=list)

def _clean(s: str) -> str:
    return re.sub('\\s+', ' ', s or '').strip(' |\t')

def _is_noise(line: str) -> bool:
    line = _clean(line)
    return not line or bool(_NOISE.match(line) or _NOISE_CONTAINS.search(line) or _RATING.match(line) or _SYMBOLS_ONLY.match(line)) or len(line) > 160

def _apply_email(jd: Optional[str]) -> Optional[str]:
    found = {m.group(0).strip('.').lower() for m in _EMAIL_ADDR.finditer(jd or '')}
    found = {a for a in found if not _PLATFORM_MAIL.search(a)}
    return found.pop() if len(found) == 1 else None

def _jd_between(lines: List[str], start: int, stop: re.Pattern) -> Optional[str]:
    out = []
    for l in lines[start:]:
        if stop.search(l):
            break
        out.append(l)
    return '\n'.join(out)[:8000] or None

def _job_key(site: str, href: str) -> str:
    _, job_id = site_job_key(href)
    if job_id:
        return f'{site}:{job_id}'
    ad = indeed_ad_key(href) if site == 'indeed' else None
    return f'indeed-ad:{ad}' if ad else clean_url(href)

def _experience(text: str) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    m = _EXPERIENCE.search(text)
    if not m:
        return (None, None, None)
    if m.group(1):
        return (m.group(0), int(m.group(1)), int(m.group(2)))
    return (m.group(0), int(m.group(3)), None)

def _set_mode(card: JobCard, text: str) -> None:
    m = _MODE.search(text or '')
    if m:
        v = m.group(1).lower()
        card.work_mode = 'remote' if v in ('remote', 'work from home', 'wfh') else 'hybrid' if v == 'hybrid' else 'on-site'

def _fill_details(card: JobCard, lines: List[str]) -> None:
    for ln in lines:
        parts = [p.strip() for p in re.split('\\s+·\\s+', ln) if p.strip()] if ' · ' in ln else [ln]
        for part in parts:
            if card.experience_text is None:
                exp = _experience(part)
                if exp[0] and len(part) <= 40:
                    card.experience_text, card.experience_min, card.experience_max = exp
                    continue
            if card.salary_text is None and _SALARY.search(part) and (len(part) <= 60):
                card.salary_text = part
                continue
            if card.company is None:
                card.company = part
                continue
            if card.location is None and (_CITY_HINT.search(part) or ',' in part or '/' in part):
                card.location = part
                continue
    _set_mode(card, ' '.join([card.location or ''] + lines[:4]))

def _make_card(site: str, href: str, title: str, detail_lines: List[str], evidence: List[str]) -> Optional[JobCard]:
    title = _clean(title)
    if not title or _is_noise(title):
        return None
    _, job_id = site_job_key(href)
    card = JobCard(site=site, title=title, url=clean_url(href), platform_job_id=job_id)
    _fill_details(card, [_clean(l) for l in detail_lines if not _is_noise(l)])
    if card.experience_text is None:
        m = _SLUG_EXP.search(unwrap_redirect(href))
        if m:
            card.experience_min, card.experience_max = (int(m.group(1)), int(m.group(2)))
            card.experience_text = f'{m.group(1)}-{m.group(2)} Yrs'
    card.evidence = ' | '.join((_clean(l) for l in evidence if _clean(l)))[:400]
    return card

def _split_title_company(title_company: str, href: str) -> Tuple[str, Optional[str]]:
    m = re.search('/j/([a-z0-9-]+?)-\\d+(?:[/?#]|$)', unwrap_redirect(href))
    if m:
        first = m.group(1).split('-')[0]
        words = title_company.split()
        for i, w in enumerate(words[1:], start=1):
            if re.sub('[^a-z0-9]', '', w.lower()) == first:
                return (' '.join(words[:i]), ' '.join(words[i:]))
    return (title_company, None)

def _one_line_card(site: str, href: str, line: str) -> Optional[JobCard]:
    first, *rest = [p.strip() for p in line.split(' · ')]
    title, company = _split_title_company(first, href)
    card = _make_card(site, href, title, [], [line])
    if card is None:
        return None
    card.company = company
    for part in rest:
        exp = _experience(part)
        if exp[0] and card.experience_text is None:
            card.experience_text, card.experience_min, card.experience_max = exp
        elif _SALARY.search(part) and card.salary_text is None:
            card.salary_text = part
        else:
            card.location = part
    _set_mode(card, card.location or '')
    return card
_PROMO_SUBJECT = re.compile('referral contest|top companies are hiring|webinar|certification|course|profile (was )?viewed|expressed interest', re.I)

def _not_alert_status(subject: str, body: str) -> str:
    if _PROMO_SUBJECT.search(subject or ''):
        return 'no_jobs'
    return 'unknown_format' if _JOBBY.search(subject or '') else 'no_jobs'

def parse_text(site: str, text: str, subject: str='') -> ParseResult:
    pattern = SITE_PATTERNS.get(site)
    if pattern is None:
        return ParseResult(status='unknown_format', note=f"no parser for site '{site}'")
    cards: List[JobCard] = []
    seen = set()
    see_all: List[str] = []
    block: List[str] = []

    def inline_text(line: str) -> str:
        t = _clean(_URL_IN_TEXT.sub('', re.sub('\\[[^\\]]*\\]\\([^)]*\\)', '', line)))
        return re.sub('^(view job|apply now|apply)\\s*:?\\s*', '', t, flags=re.I).strip(' :|')
    keyed_inline = set()
    for raw in (text or '').splitlines():
        for u in _URL_IN_TEXT.findall(raw):
            if pattern.search(unwrap_redirect(u)) and inline_text(raw) and (not _is_noise(inline_text(raw))):
                keyed_inline.add(_job_key(site, u))
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        if _SEPARATOR.match(line):
            block = []
            continue
        urls = _URL_IN_TEXT.findall(line)
        see_all += [u for u in urls if 'f_TPR=' in u]
        job_urls = [u for u in urls if pattern.search(unwrap_redirect(u))]
        if not job_urls:
            if not urls:
                block.append(line)
            continue
        href = job_urls[0]
        key = _job_key(site, href)
        inline = inline_text(line)
        if (not inline or _is_noise(inline)) and key in keyed_inline:
            block = []
            continue
        content = [l for l in block if not _is_noise(l)]
        if inline and (not _is_noise(inline)):
            content.append(inline)
        block = []
        if key in seen or not content:
            continue
        seen.add(key)
        if len(content) == 1 and ' · ' in content[0]:
            card = _one_line_card(site, href, content[0])
        elif len(content) >= 3:
            card = _make_card(site, href, content[-3], content[-2:], content)
        elif len(content) == 2:
            card = _make_card(site, href, content[0], content[1:], content)
        else:
            card = _make_card(site, href, content[0], [], content)
        if card:
            cards.append(card)
    if cards:
        return ParseResult(status='parsed', cards=cards, see_all_urls=see_all)
    return ParseResult(status=_not_alert_status(subject, text), note='no job links found in text', see_all_urls=see_all)

def _lines(node: Tag) -> List[str]:
    return [s for s in (_clean(x) for x in node.get_text('\n').split('\n')) if s]
_INVITE_LINK = re.compile('my\\.naukri\\.com/AL/ResdexRMJMail', re.I)
_INVITE_HEAD = re.compile('invited to apply to this job|we look forward to hearing from you about this role', re.I)
_SENT_AGO = re.compile('^sent \\d+\\s*\\w{0,7} ago$', re.I)
_REVIEWS = re.compile('^\\(?\\s*[\\d,.]+k?\\s+reviews?\\s*\\)?$', re.I)

def _naukri_invite(soup: BeautifulSoup, links) -> Optional[JobCard]:
    apply = next((h for _, h in links if _INVITE_LINK.search(h)), None)
    if not apply:
        return None
    lines = [l for l in _lines(soup) if not (_RATING.match(l) or _REVIEWS.match(l) or _SENT_AGO.match(l))]
    start = next((i for i, l in enumerate(lines) if _INVITE_HEAD.search(l)), None)
    if start is None or start + 2 >= len(lines):
        return None
    company, title = (lines[start + 1], lines[start + 2])
    pair = [company, title]
    if any((re.match('^(posted by|hiring for)\\s', l, re.I) for l in pair)) and start + 3 < len(lines):
        recruiter = next((l[10:].strip() for l in pair if l.lower().startswith('posted by ')), None)
        client = next((re.sub('^hiring for\\s+', '', l, flags=re.I).strip() for l in pair if l.lower().startswith('hiring for ')), None)
        if recruiter and client:
            company = f'{recruiter} (hiring for {client})'
        else:
            company = recruiter or client
        title = lines[start + 3]
        start += 1
    card = JobCard(site='naukri', title=title, company=company, url=clean_url(apply))
    head = lines[start + 3:start + 9]
    for ln in head:
        if ln.lower() == 'apply now':
            break
        exp = _experience(ln)
        if exp[0] and card.experience_text is None:
            card.experience_text, card.experience_min, card.experience_max = exp
        elif _SALARY.search(ln) and card.salary_text is None:
            card.salary_text = ln
        elif re.search('\\b(in office|office|remote|hybrid|work from home)\\b', ln, re.I) and card.work_mode is None:
            _set_mode(card, ln) if _MODE.search(ln) else setattr(card, 'work_mode', 'on-site')
        elif card.location is None:
            card.location = ln
    jd_start = next((i for i, l in enumerate(lines) if l.lower() == 'job description'), None)
    if jd_start is not None:
        jd = []
        for l in lines[jd_start + 1:]:
            if l.lower().startswith('you are receiving'):
                break
            jd.append(l)
        card.jd_text = '\n'.join(jd)[:8000] or None
    card.evidence = ' | '.join(lines[start:start + 9])[:400]
    return card
_JD_STOP = re.compile("^(apply\\s*(now)?\\s*→?$|apply faster on the app|i'm$|i’m$|you are receiving|you received this|if you no longer|unsubscribe|thrilled to have you|your current profile details|learn more$|do you want to get more jobs)", re.I)
_LABELLED = re.compile('^(exp|experience|salary|ctc|location|job type|work settings?)\\s*:\\s*(.+)$', re.I)

def _apply_labelled(card: JobCard, label: str, value: str) -> None:
    label = label.lower()
    if label in ('exp', 'experience') and card.experience_text is None:
        exp = _experience(value)
        card.experience_text, card.experience_min, card.experience_max = exp if exp[0] else (value, None, None)
    elif label in ('salary', 'ctc') and card.salary_text is None:
        card.salary_text = value
    elif label == 'location' and card.location is None:
        card.location = value
    elif label.startswith('work setting'):
        _set_mode(card, value)

def _shine_recruiter(lines: List[str]) -> Optional[JobCard]:
    card: Optional[JobCard] = None
    mail_by = next((i for i, l in enumerate(lines[:15]) if l.lower().startswith('mail by ')), None)
    if mail_by is not None and mail_by + 1 < len(lines):
        card = JobCard(site='shine', company=lines[mail_by][8:].strip(), title=lines[mail_by + 1], url='')
        k = mail_by + 2
        for l in lines[k:k + 8]:
            m = _LABELLED.match(l)
            if m:
                _apply_labelled(card, m.group(1), m.group(2))
            k += 1
            if l.lower() == 'apply now':
                break
        card.jd_text = _jd_between(lines, k, _JD_STOP)
        card.evidence = ' | '.join(lines[mail_by:mail_by + 7])[:400]
    elif any((re.search('recruiter has reached out', l, re.I) for l in lines[:20])):
        i = next((i for i, l in enumerate(lines) if l.lower() == 'the role'), None)
        if i is None:
            return None
        head = []
        for l in lines[i + 1:i + 11]:
            if l.lower() in ("i'm", 'i’m', 'job description'):
                break
            head.append(l)
        if head and re.fullmatch('[A-Z]{1,3}', head[0]):
            head = head[1:]
        if len(head) < 2:
            return None
        card = JobCard(site='shine', company=head[0], title=head[1], url='')
        _fill_details(card, [head[0]] + head[2:])
        card.company = head[0]
        jd_i = next((k for k, l in enumerate(lines) if l.lower() == 'job description'), None)
        if jd_i is not None:
            card.jd_text = _jd_between(lines, jd_i + 1, _JD_STOP)
        card.evidence = ' | '.join(lines[i:i + 8])[:400]
    if card is None:
        return None
    _set_mode(card, card.location or '')
    card.apply_email = _apply_email(card.jd_text)
    return card

def _indeed_match(soup: BeautifulSoup, links, subject: str) -> Optional[JobCard]:
    m = re.match('^(.+?) @ (.+)$', subject or '')
    job_links = [h for _, h in links if SITE_PATTERNS['indeed'].search(h)]
    if not m or not job_links:
        return None
    title, company = (m.group(1).strip(), m.group(2).strip())
    card = JobCard(site='indeed', title=title, company=company, url=clean_url(job_links[0]), platform_job_id=site_job_key(job_links[0])[1])
    lines = _lines(soup)
    i = next((k for k in range(len(lines) - 1) if lines[k] == title and lines[k + 1] == company), None)
    if i is not None:
        k = i + 2
        if k < len(lines) and (not re.match('^(salary|job type|work settings?|hiring)', lines[k], re.I)):
            card.location = lines[k]
        for k in range(i + 2, min(i + 16, len(lines) - 1)):
            lab = lines[k].lower()
            if lab == 'salary':
                card.salary_text = lines[k + 1]
            elif lab.startswith('work setting'):
                _set_mode(card, ' '.join(lines[k + 1:k + 3]))
            elif lab == 'job description preview':
                card.jd_text = _jd_between(lines, k + 1, _JD_STOP)
                card.jd_status = 'preview' if card.jd_text else None
                break
        card.evidence = ' | '.join(lines[i:i + 10])[:400]
    _set_mode(card, card.location or '') if card.work_mode is None else None
    return card
_KV_LABEL = re.compile('^(job role|role|position|location|what you will receive|ctc|salary|stipend|experience|about the company)\\s*:?\\s*(.*)$', re.I)

def _internshala_message(lines: List[str], subject: str) -> Optional[JobCard]:
    fields: Dict[str, str] = {}
    for k, l in enumerate(lines):
        m = _KV_LABEL.match(l)
        if not m:
            continue
        value = m.group(2).strip()
        if not value and k + 1 < len(lines) and lines[k + 1].startswith(':'):
            value = lines[k + 1].lstrip(': ').strip()
        if value:
            fields.setdefault(m.group(1).lower(), value)
    role = fields.get('job role') or fields.get('role') or fields.get('position')
    m = re.search('details for (?:the )?(.+?) (?:position|role|opening)', subject or '', re.I)
    subject_role = m.group(1).strip() if m else None
    hi = next((k for k, l in enumerate(lines[:6]) if l.lower().startswith('hi ')), None)
    if hi is None:
        return None
    head = [l for l in lines[:hi] if l.lower() != 'internshala' and (not _is_noise(l))]
    company = None
    hm = re.match('^(.+?) is hiring (?:for )?(?:an? )?(.+)$', head[0], re.I) if head else None
    if hm:
        company, role = (hm.group(1).strip(), role or hm.group(2).strip())
    elif head and len(head[0]) <= 60:
        company = head[0]
    if not role and (not subject_role):
        return None
    title = role or subject_role
    if role and subject_role and (subject_role.lower() not in role.lower()):
        title = f'{subject_role} ({role})'
    card = JobCard(site='internshala', title=title, company=company, url='', location=fields.get('location'), salary_text=fields.get('what you will receive') or fields.get('ctc') or fields.get('salary'))
    _set_mode(card, card.location or '')
    card.jd_text = _jd_between(lines, hi + 1, _JD_STOP)
    card.apply_email = _apply_email(card.jd_text)
    card.evidence = ' | '.join(lines[:12])[:400]
    return card

def parse_html(site: str, html: str, subject: str='') -> ParseResult:
    pattern = SITE_PATTERNS.get(site)
    if pattern is None:
        return ParseResult(status='unknown_format', note=f"no parser for site '{site}'")
    soup = BeautifulSoup(html, 'html.parser')
    for t in soup(['style', 'script', 'head', 'title']):
        t.decompose()
    links = [(a, unwrap_redirect(a['href'])) for a in soup.find_all('a', href=True)]
    if site == 'naukri':
        invite = _naukri_invite(soup, links)
        if invite:
            invite.apply_email = _apply_email(invite.jd_text)
            return ParseResult(status='parsed', cards=[invite], note='recruiter invite')
    if site == 'indeed':
        card = _indeed_match(soup, links, subject)
        if card:
            return ParseResult(status='parsed', cards=[card], note='job match')
    if site == 'shine':
        card = _shine_recruiter(_lines(soup))
        if card:
            return ParseResult(status='parsed', cards=[card], note='recruiter message (no public job page)')
    see_all = [h for _, h in links if 'f_TPR=' in h]
    anchors = [(a, h) for a, h in links if pattern.search(h)]
    if not anchors and site == 'internshala':
        card = _internshala_message(_lines(soup), subject)
        if card:
            return ParseResult(status='parsed', cards=[card], note='employer message (no public job page)')
    if not anchors:
        return ParseResult(status=_not_alert_status(subject, soup.get_text(' ')), note='no job links found', see_all_urls=see_all)
    order: List[str] = []
    groups: Dict[str, List[Tuple[Tag, str]]] = {}
    for a, h in anchors:
        key = _job_key(site, h)
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append((a, h))

    def keys_in(node: Tag) -> set:
        return {_job_key(site, unwrap_redirect(x['href'])) for x in node.find_all('a', href=True) if pattern.search(unwrap_redirect(x['href']))}
    cards: List[JobCard] = []
    for key in order:
        a, href = groups[key][0]
        container: Tag = a
        node = a
        for _ in range(12):
            parent = node.parent
            if parent is None or parent.name in ('body', 'html', '[document]'):
                break
            if len(keys_in(parent)) > 1:
                break
            container = node = parent
        lines = [l for l in _lines(container) if not _is_noise(l)]
        if not lines:
            continue
        anchor_titles = []
        for x, _ in groups[key]:
            first = next((l for l in _lines(x) if not _is_noise(l)), '')
            if first:
                anchor_titles.append(first)
        title = anchor_titles[0] if anchor_titles else lines[0]
        if title in lines:
            details = lines[lines.index(title) + 1:]
        else:
            details = lines
        if ' · ' in title and (not anchor_titles):
            first, *rest = [p.strip() for p in title.split(' · ')]
            title, details = (first, [' · '.join(rest)] + details)
        card = _make_card(site, href, title, details, lines)
        if card:
            if len(order) == 1:
                all_lines = _lines(container)
                k = next((i for i, l in enumerate(all_lines) if re.match('^apply\\s*(now)?\\s*→?$', l, re.I)), None)
                if k is not None and len(all_lines) - k > 8:
                    card.jd_text = _jd_between(all_lines, k + 1, _JD_STOP)
                    card.apply_email = _apply_email(card.jd_text)
            cards.append(card)
    if not cards:
        return ParseResult(status='unknown_format', note='job links found but no readable titles', see_all_urls=see_all)
    return ParseResult(status='parsed', cards=cards, see_all_urls=see_all)
TEXT_FIRST = {'linkedin'}

def parse_alert(site: str, email: AlertEmail) -> ParseResult:
    order = ('text', 'html') if site in TEXT_FIRST else ('html', 'text')
    best: Optional[ParseResult] = None
    for kind in order:
        body = email.text if kind == 'text' else email.html
        if not body:
            continue
        res = parse_text(site, body, email.subject) if kind == 'text' else parse_html(site, body, email.subject)
        if res.status == 'parsed':
            if best and best.see_all_urls and (not res.see_all_urls):
                res.see_all_urls = best.see_all_urls
            return res
        best = best or res
    return best or ParseResult(status='no_jobs', note='empty email')
