from __future__ import annotations
import base64
import datetime as dt
import json
import re
import zlib
from typing import Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
_DROP_PARAMS = {'trk', 'trkemail', 'trackingid', 'refid', 'lipi', 'midtoken', 'midsig', 'otptoken', 'eid', 'loid', 'trackingcode', 'src', 'source', 'sid', 'ref', 'referrer', 'from', 'mailer', 'campaign', 'cid', 'tk', 'alid', 'advn', 'adid', 'sjdu', 'acatk', 'pub', 'vjs', 'xkcb', 'from_email', 'utm', 'jsauth', 'enckey', 'auth', 'bb', 'rjptk'}
_DROP_PREFIXES = ('utm_', 'mc_', '_hs', 'hsa_', 'fbclid', 'gclid', 'li_', 'mi_')
_KEEP_PARAMS = {'jk', 'currentjobid', 'jobid', 'job_id', 'id', 'gh_jid', 'lever-via'}
_LINKEDIN_JOB = re.compile('/jobs/view/(?:[^/?#]*?-)?(\\d{6,})')
_LINKEDIN_CURRENT = re.compile('(?:^|&)currentJobId=(\\d{6,})', re.I)
_INDEED_JK = re.compile('(?:^|&)jk=([0-9a-f]{10,})', re.I)
_NAUKRI_ID = re.compile('-(\\d{9,})(?:\\?|$|/)')
_IIMJOBS_JOB = re.compile('/j/[a-z0-9-]*?-?(\\d{5,})(?:\\.html)?(?:[/?#]|$)', re.I)
_IIMJOBS_JOBID = re.compile('(?:^|&)jobId=(\\d{5,})', re.I)
_INTERNSHALA_JOB = re.compile('/(?:job/detail|internship/detail|appcast/job)/[a-z0-9-]*?(\\d{6,})(?:[/?#]|$)', re.I)
_INDEED_JRTK = re.compile('(?:^|&)jrtk=[^&]*?-([0-9a-f]{12,})(?:&|$)', re.I)
_REDIRECT_PARAMS = ('url', 'u', 'dest', 'destination', 'redirect', 'redirect_url', 'target', 'r')
_SES_CLICK = re.compile('^/CL0/([^/]+)/')
_INDEED_CTS = re.compile('^/v3/([A-Za-z0-9_-]{20,})')

def _decode_indeed_cts(token: str) -> Optional[str]:
    try:
        packed = base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))
        data = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(packed, 65536)
        inner = json.loads(data.decode('utf-8', errors='replace')).get('u')
    except Exception:
        return None
    return inner if isinstance(inner, str) and inner.startswith(('http://', 'https://')) else None

def _unwrap_once(url: str) -> Optional[str]:
    parts = urlsplit(url)
    host = parts.netloc.lower()
    m = _SES_CLICK.match(parts.path)
    if m and unquote(m.group(1)).startswith(('http://', 'https://')):
        return unquote(m.group(1))
    if host.endswith('cts.indeed.com'):
        m = _INDEED_CTS.match(parts.path)
        if m:
            return _decode_indeed_cts(m.group(1))
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key in _REDIRECT_PARAMS:
        val = params.get(key)
        if val and unquote(val).startswith(('http://', 'https://')):
            return unquote(val)
    return None

def unwrap_redirect(url: str) -> str:
    for _ in range(3):
        inner = _unwrap_once(url)
        if not inner:
            return url
        url = inner
    return url

def site_job_key(url: str) -> Tuple[Optional[str], Optional[str]]:
    parts = urlsplit(unwrap_redirect(url))
    host = parts.netloc.lower()
    if 'linkedin.com' in host:
        m = _LINKEDIN_JOB.search(parts.path) or _LINKEDIN_CURRENT.search(parts.query)
        return ('linkedin', m.group(1)) if m else ('linkedin', None)
    if 'indeed.' in host:
        m = _INDEED_JK.search(parts.query)
        return ('indeed', m.group(1)) if m else ('indeed', None)
    if 'naukri.com' in host:
        m = _NAUKRI_ID.search(parts.path + '?')
        return ('naukri', m.group(1)) if m else ('naukri', None)
    if 'iimjobs.com' in host:
        m = _IIMJOBS_JOB.search(parts.path) or _IIMJOBS_JOBID.search(parts.query)
        return ('iimjobs', m.group(1)) if m else ('iimjobs', None)
    if 'internshala.com' in host:
        m = _INTERNSHALA_JOB.search(parts.path)
        return ('internshala', m.group(1)) if m else ('internshala', None)
    return (None, None)

def indeed_ad_key(url: str) -> Optional[str]:
    parts = urlsplit(unwrap_redirect(url))
    if 'indeed.' not in parts.netloc.lower() or '/pagead/' not in parts.path:
        return None
    m = _INDEED_JRTK.search(parts.query)
    if m:
        return m.group(1)
    ad = dict(parse_qsl(parts.query)).get('ad')
    return ad[-24:] if ad else None

def is_action_link(url: str) -> bool:
    u = unwrap_redirect(url or '').lower()
    return any((t in u for t in ('one-click-apply', 'jsauth=', '/oneclickapply', 'quickapply', 'not-interested', 'resdexrmjmail', 'applybroadcastmail')))

def clean_url(url: str) -> str:
    url = (url or '').strip()
    if not url:
        return url
    url = unwrap_redirect(url)
    if is_action_link(url):
        return ''
    parts = urlsplit(url)
    scheme = 'https' if parts.scheme in ('http', 'https', '') else parts.scheme
    host = parts.netloc.lower()
    platform, job_id = site_job_key(url)
    if platform == 'linkedin' and job_id:
        return f'https://www.linkedin.com/jobs/view/{job_id}/'
    if platform == 'indeed' and job_id:
        base = host if host.endswith('indeed.com') else 'in.indeed.com'
        if base in ('indeed.com', 'www.indeed.com', 'match.indeed.com'):
            base = 'in.indeed.com'
        return f'https://{base}/viewjob?jk={job_id}'
    if platform == 'indeed' and '/pagead/' in parts.path:
        return ''
    kept = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        lk = k.lower()
        if lk in _KEEP_PARAMS:
            kept.append((k, v))
        elif lk in _DROP_PARAMS or lk.startswith(_DROP_PREFIXES) or 'token' in lk or ('sig' in lk):
            continue
    path = re.sub('/{2,}', '/', parts.path) or '/'
    return urlunsplit((scheme, host, path, urlencode(kept), ''))

def has_sensitive_params(url: str) -> bool:
    q = urlsplit(url or '').query.lower()
    return any((t in q for t in ('otptoken', 'midtoken', 'midsig', 'token=', 'sig=', 'jsauth', 'enckey')))

def gmail_web_link(gmail_msgid: Optional[str], address: Optional[str]=None) -> Optional[str]:
    if not gmail_msgid or not str(gmail_msgid).isdigit():
        return None
    who = f'?authuser={address}' if address else ''
    return f'https://mail.google.com/mail/{who}#all/{int(gmail_msgid):x}'

def freshness_lower_bound(url: str, email_date: dt.datetime) -> Optional[dt.datetime]:
    q = dict(parse_qsl(urlsplit(url or '').query))
    tpr = q.get('f_TPR') or q.get('f_tpr')
    if not tpr:
        return None
    m = re.fullmatch('a(\\d{9,11})-?(\\d{9,11})?', tpr)
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1)), tz=dt.timezone.utc)
    m = re.fullmatch('r(\\d{1,9})', tpr)
    if m:
        return email_date - dt.timedelta(seconds=int(m.group(1)))
    return None
