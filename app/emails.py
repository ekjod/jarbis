from __future__ import annotations
import datetime as dt
import email.policy
import email.utils
import json
import re
import sqlite3
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
import yaml
from . import audit
from .config import Config
from .cvs import cv_file_path
from .db import utcnow
from .mail.imap_client import GmailAuthError, GmailError, GmailIMAP, has_credentials

class EmailRulesError(Exception):
    pass

def load_email_rules(cfg: Config) -> Dict:
    path = Path(cfg.email_rules)
    if not path.is_file():
        raise EmailRulesError(f'{path} is missing')
    try:
        rules = yaml.safe_load(path.read_text(encoding='utf-8'))
        for key in ('subject', 'opening', 'mba_line', 'close', 'signature', 'bullets', 'families'):
            rules[key]
        for b in rules['bullets'].values():
            b['rx'] = re.compile('(?<![a-z0-9])(?:' + b['jd'] + ')(?![a-z0-9])', re.I)
        for d in rules.get('new_domains', []):
            d['rx'] = re.compile('(?<![a-z0-9])(?:' + d['pattern'] + ')(?![a-z0-9])', re.I)
        rules['prefix_rx'] = re.compile(rules.get('role_prefixes') or '^$', re.I)
    except (KeyError, TypeError, re.error, yaml.YAMLError) as exc:
        raise EmailRulesError(f'email_rules.yaml has a problem: {exc}') from exc
    from .person import PersonError
    try:
        rules['_person'] = cfg.person
    except PersonError as exc:
        raise EmailRulesError(str(exc)) from exc
    return rules

@dataclass
class Composed:
    subject: str
    body: str
    salutation: str
    role: str
    company: str
    bullets: List[str]
    warnings: List[str] = field(default_factory=list)
    followed: List[str] = field(default_factory=list)
    parts: Dict = field(default_factory=dict)
_CITY = re.compile('\\b(gurgaon|gurugram|delhi|ncr|noida|mumbai|bangalore|bengaluru|pune|hyderabad|chennai|kolkata|ahmedabad|jaipur|thane|navi mumbai|india|remote|hybrid)\\b', re.I)

def tidy_caps(text: str) -> str:
    letters = re.sub('[^A-Za-z]', '', text or '')
    if len(letters) < 8 or letters != letters.upper():
        return text

    def fix(m: re.Match) -> str:
        w = m.group(0)
        return w if len(w) <= 4 and w not in ('LTD', 'PVT', 'THE', 'AND', 'FOR', 'WITH') else w.capitalize()
    return re.sub('[A-Z]+', fix, text)

def employer_name(company: Optional[str]) -> str:
    company = (company or '').strip()
    m = re.search('\\(hiring for ([^)]+)\\)\\s*$', company, re.I)
    return tidy_caps(m.group(1).strip() if m else company)

def clean_role(title: str, company: str, apply_email: Optional[str], rules: Dict) -> str:
    t = re.sub('\\s+', ' ', title or '').strip()
    for _ in range(3):
        t2 = rules['prefix_rx'].sub('', t).strip(' |,:-–')
        if t2 == t:
            break
        t = t2
    domain = (apply_email or '').split('@')[-1].split('.')[0].lower()
    company_words = {w.lower() for w in re.findall('[A-Za-z]{3,}', company or '')}
    parts = [p.strip() for p in re.split('\\s+[-–|]\\s*|\\s*[-–|]\\s+', t) if p.strip()]
    while len(parts) > 1:
        last = parts[-1]
        words = {w.lower() for w in re.findall('[A-Za-z]{3,}', last)}
        is_city = bool(_CITY.fullmatch(last.strip(' ()'))) or bool(re.fullmatch('(at )?[A-Za-z ,/&]+', last) and all((_CITY.search(w) for w in re.split('[,/&]| and ', last) if w.strip())))
        is_company = bool(words & company_words) or (domain and any((domain.startswith(w) for w in words)))
        if is_city or is_company:
            parts.pop()
        else:
            break
    t = ' - '.join(parts)
    city = '(gurgaon|gurugram|delhi|ncr|mumbai|noida|bangalore|bengaluru|pune|hyderabad|chennai|kolkata)'
    t = re.sub('\\s+(at|in)\\s+' + city + '\\b.*$', '', t, flags=re.I)
    t = re.sub('^(in|at)\\s+' + city + '\\b\\s*', '', t, flags=re.I)
    return tidy_caps(t.strip(' |,:-–')) or (title or '').strip()

def salutation(apply_email: Optional[str], jd: str) -> str:
    local = (apply_email or '').split('@')[0]
    first = re.split('[._\\-\\d]+', local)[0] if local else ''
    text = re.sub('\\S+@\\S+', ' ', jd or '')
    if 3 <= len(first) <= 15 and re.search('(?<![A-Za-z])' + re.escape(first) + '(?![A-Za-z])', text, re.I):
        return f'Hi {first.capitalize()},'
    return 'Dear Hiring Team,'
_DETAIL_ASKS = {'notice': 'notice\\s*period|joining\\s*(time|date)|availability|when\\s+can\\s+you\\s+join', 'current_ctc': 'current\\s*(ctc|salary|compensation|package)', 'expected_ctc': 'expected\\s*(ctc|salary|compensation|package)|salary\\s*expectations?', 'location': 'current\\s*(location|city)|location\\s*preference|preferred\\s*location', 'experience': 'total\\s*(work\\s*)?experience|years\\s*of\\s*experience|relevant\\s*experience', 'linkedin': 'linked\\s*in\\s*(profile|url|link)'}
_ASK = '(mention|include|share|specify|state|along\\s+with|with\\s+your|provide|send\\s+your|write)'
_UNKNOWN_ASK = re.compile(_ASK + '[^.\\n]{0,40}\\b(reason\\s+for\\s+(change|leaving)|portfolio|cover\\s+letter|references?|photo(graph)?|aadha?a?r|pan\\b|date\\s+of\\s+birth|age|gender)', re.I)
_SUBJECT = re.compile('subject(?:\\s*line)?\\s*(?:(?:as|should\\s+be|must\\s+be|to\\s+be|format|like|:|-|–|=)\\s*)*[\\"“\'‘]([^\\"”\'’\\n]{4,120})[\\"”\'’]', re.I)
_SUBJECT_BARE = re.compile('subject(?:\\s*line)?\\s*(?:as|should\\s+be|must\\s+be|:|–|=)\\s*([^\\n]{4,120}?)\\s*(?:$|\\n|\\.(?:\\s|$))', re.I | re.M)
_SUBJECT_MENTION = re.compile('mention\\s+[\\"“\'‘]([^\\"”\'’\\n]{2,80})[\\"”\'’]\\s+in\\s+the\\s+subject', re.I)
_REF = re.compile('\\b(?:job\\s*(?:code|id|ref(?:erence)?)|ref(?:erence)?\\s*(?:no\\.?|number|id|code)?|requisition\\s*(?:id|no\\.?))\\s*[:#\\-–]?\\s*(?=[A-Z0-9/_.\\-]*\\d)([A-Z0-9][A-Z0-9/_.\\-]{2,24})\\b', re.I)

def _fill_placeholders(text: str, role: str, company: str, person) -> (str, List[str]):
    t = text.strip().strip(' .')
    name = person.name
    loc = person.placeholders.get('location') or person.location or None
    exp = person.placeholders.get('experience') or None
    subs = [("[\\[<{(]\\s*(?:your\\s+|full\\s+|candidate'?s?\\s+|applicant'?s?\\s+)*name\\s*[\\]>})]", name), ('[\\[<{(]\\s*(?:position|role|designation|job\\s*title|post)(?:\\s+applied(?:\\s+for)?)?\\s*[\\]>})]', role), ('[\\[<{(]\\s*(?:current\\s+)?(?:location|city)\\s*[\\]>})]', loc), ('[\\[<{(]\\s*(?:total\\s+)?(?:experience|exp|years)\\s*[\\]>})]', exp), ('[\\[<{(]\\s*company(?:\\s+name)?\\s*[\\]>})]', company), ("\\b(?:your|full|candidate'?s?|applicant'?s?)\\s+name\\b", name), ('(?<![A-Za-z])name(?![A-Za-z])', name), ('\\b(?:position|role)\\s+applied(?:\\s+for)?\\b', role)]
    for rx, val in subs:
        if val:
            t = re.sub(rx, lambda _m, v=val: v, t, flags=re.I)
    parts = re.split('(\\s*[-–|_/]\\s*)', t)
    if len(parts) > 1:
        labels = [('(current\\s+)?(location|city)', loc), ('(position|role|designation|post|job\\s*title)(\\s+applied(\\s+for)?)?', role), ('(total\\s+)?(experience|exp)', exp), ('company(\\s+name)?', company)]
        for i, part in enumerate(parts):
            for rx, val in labels:
                if val and re.fullmatch(rx, part.strip(), re.I):
                    parts[i] = val
        t = ''.join(parts)
    left = re.findall('[\\[<{][^\\]>}]{1,30}[\\]>}]', t)
    return (t, left)

def post_instructions(jd: str, role: str, company: str, expected: str, person) -> Dict:
    out = {'subject': None, 'details': [], 'unresolved': [], 'followed': []}
    text = jd or ''
    mention = _SUBJECT_MENTION.search(text)
    m = None if mention else _SUBJECT.search(text) or _SUBJECT_BARE.search(text)
    if mention:
        out['subject_add'] = mention.group(1).strip()
        out['followed'].append(f"'{out['subject_add']}' added to the subject as the post asks")
    if m:
        subj, left = _fill_placeholders(m.group(1), role, company, person)
        if left or len(subj) < 4:
            out['unresolved'].append(f"the post asks for subject '{m.group(1).strip()}' (couldn't fill {', '.join(left)})")
        else:
            out['subject'] = subj
            out['followed'].append(f"subject line as the post asks: '{subj}'")
    if re.search('(quote|mention|include)[^.\\n]{0,30}(job\\s*code|job\\s*id|ref(erence)?|requisition)', text, re.I):
        r = _REF.search(text)
        if r and r.group(1).lower() not in ('in', 'the', 'your'):
            code = r.group(1)
            out['ref'] = code
            out['followed'].append(f'reference {code} quoted in the subject')
        else:
            out['unresolved'].append("the post asks you to quote a reference that wasn't found in it")
    for key, line in person.details():
        rx = _DETAIL_ASKS[key]
        if re.search(_ASK + '[^.\\n]{0,60}' + rx, text, re.I) or re.search(rx + '[^.\\n]{0,20}(is\\s+)?(mandatory|must|required)', text, re.I):
            out['details'].append(line.format(expected=expected))
    if out['details']:
        out['followed'].append('details the post asks for: ' + ', '.join((d.split(':')[0] for d in out['details'])))
    u = _UNKNOWN_ASK.search(text)
    if u:
        out['unresolved'].append(f'the post asks for something not in PROFILE.md ({u.group(2)}): check it')
    return out

def compose(job: Dict, rules: Dict) -> Composed:
    jd = job.get('jd_text') or ''
    family = job.get('role_family') or 'other'
    fam = rules['families'].get(family) or rules['families']['other']
    company = employer_name(job.get('company')) or 'your team'
    role = clean_role(job.get('role_title') or '', company + ' ' + (job.get('company') or ''), job.get('apply_email'), rules)
    warnings: List[str] = []
    order = fam['order']
    text = (job.get('role_title') or '') + '\n' + jd
    scored = []
    for rank, key in enumerate(order):
        b = rules['bullets'][key]
        hits = len(set((m.group(0).lower() for m in b['rx'].finditer(text))))
        scored.append((-hits, rank, key))
    ranked = [k for _, _, k in sorted(scored)]
    person = rules['_person']
    names = [g[0] for g in rules.get('groups') or []]

    def group(k):
        if rules['bullets'][k].get('group'):
            return rules['bullets'][k]['group']
        pre = k.split('_')[0]
        return pre if pre in names[:-1] else names[-1] if names else ''
    if rules.get('groups'):
        hits = {k: -h for h, _r, k in scored}
        chosen = []
        for g, n, *opt in rules['groups']:
            pool = [k for k in ranked if group(k) == g and ('relevant' not in opt or hits[k] > 0)]
            chosen += pool[:int(n)]
        chosen = chosen[:int(rules.get('bullets_per_email', 4))]
    else:
        chosen = ranked[:int(rules.get('bullets_per_email', 3))]
        chosen.sort(key=lambda k: (-len(set((m.group(0).lower() for m in rules['bullets'][k]['rx'].finditer(text)))), order.index(k)))
    for k in list(chosen):
        after = rules['bullets'][k].get('after')
        if after and after in chosen:
            chosen.remove(k)
            chosen.insert(chosen.index(after) + 1, k)
    bullets = []
    for i, k in enumerate(chosen):
        b = rules['bullets'][k]
        follows = b.get('after') and i > 0 and (chosen[i - 1] == b['after'])
        t = b['text'] if follows or not b.get('after') else b.get('alone', b['text'])
        at = re.match('At [^,]{2,40}, ', t)
        if at and any((bb.startswith(at.group(0)) for bb in bullets)):
            t = t[len(at.group(0)):]
            t = t[0].upper() + t[1:]
        bullets.append(t)
    uses_gmr = bool(names) and any((group(k) == names[0] for k in chosen))
    domain = next((d for d in rules.get('new_domains', []) if d['rx'].search(job.get('role_title') or '' if d.get('title_only') else text)), None)
    want = fam['want'].format(company=company)
    if domain:
        tail = want if re.match("I\\b|I'", want) else want[0].lower() + want[1:]
        closing_line = f"I'm new to {domain['label']}, but {fam['link']}, and {tail}"
    else:
        closing_line = want
    greet = salutation(job.get('apply_email'), jd)
    opening = rules['opening'].format(role=role, company=company)
    mba = rules['mba_line'].format(experience_kind=fam['experience_kind'], and_gmr=rules.get('and_gmr', '') if uses_gmr else '')
    lim = rules.get('words') or {}

    def _words(bs):
        return len(re.findall('\\S+', '\n'.join([opening, mba, *bs, closing_line, rules['close']])))
    while lim.get('max') and len(bullets) > 3 and (_words(bullets) > lim['max']) and (not names or group(chosen[len(bullets) - 1]) == names[-1]):
        bullets.pop()
    from .forms.answers import _band_midpoint_lpa
    mid = _band_midpoint_lpa(job.get('salary_text') or '')
    asks = post_instructions(jd, role, company, f'{mid:g}' if mid is not None else f'{person.expected_ctc_default:g}', person)
    details = [' · '.join(asks['details'])] if asks['details'] else []
    body = '\n'.join([greet, '', opening, '', mba, *[f'• {b}' for b in bullets], '', *(details + [''] if details else []), closing_line, '', rules['close'], '', rules['signature']])
    subject = asks['subject'] or rules['subject'].format(role=role, company=company)
    if asks.get('subject_add') and asks['subject_add'].lower() not in subject.lower():
        subject = f'{subject} – {asks['subject_add']}'
    if asks.get('ref') and asks['ref'].lower() not in subject.lower():
        subject = f'{subject} (Ref: {asks['ref']})'
    words = _words(bullets)
    if lim and (not lim.get('min', 0) <= words <= lim.get('max', 10 ** 6)):
        warnings.append(f'{words} words (target {lim.get('min')}–{lim.get('max')})')
    if job.get('fit_decision') != 'apply':
        warnings.append(f'job is on the {job.get('fit_decision') or 'unscored'} list: ' + '; '.join(json.loads(job.get('fit_reasons') or '[]')[:2]))
    domain_name = (job.get('apply_email') or '').split('@')[-1].lower()
    if domain_name and (not re.search('gmail|yahoo|outlook|hotmail|rediff', domain_name)):
        stem = domain_name.split('.')[0]
        if not any((stem.startswith(w.lower()[:5]) for w in re.findall('[A-Za-z]{4,}', job.get('company') or ''))):
            warnings.append(f"the address ({domain_name}) doesn't look like {company}'s: check the company name")
    warnings += [f'check: {u}' for u in asks['unresolved']]
    return Composed(subject=subject, body=body, salutation=greet, role=role, company=company, bullets=bullets, warnings=warnings, followed=asks['followed'], parts={'greet': greet, 'opening': opening, 'details': details, 'close': rules['close'], 'signature': rules['signature']})

def address_evidence(jd: str, address: str) -> str:
    for line in (jd or '').splitlines():
        if address.lower() in line.lower():
            return line.strip()[:300]
    return ''

def _build_message(cfg: Config, comp: Composed, to_addr: str, real_to: str, cv_path: Optional[Path], cv_name: Optional[str]) -> EmailMessage:
    msg = EmailMessage(policy=email.policy.SMTP)
    msg['From'] = f'{cfg.person.name} <{cfg.addresses.send_from}>'
    msg['To'] = to_addr
    subject = comp.subject
    if cfg.test_mode.enabled:
        subject = f'[TEST → {real_to}] {subject}'
    msg['Subject'] = subject
    msg['Date'] = email.utils.formatdate(localtime=True)
    msg['Message-ID'] = email.utils.make_msgid(domain='jobassistant.local')
    msg.set_content(comp.body)
    if cv_path:
        msg.add_attachment(cv_path.read_bytes(), maintype='application', subtype='pdf', filename=cv_name)
    return msg

def _today_count(conn: sqlite3.Connection, cfg: Config, method: Optional[str]=None) -> int:
    tz = ZoneInfo(cfg.timezone)
    start = dt.datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    sql = 'SELECT COUNT(*) FROM applications WHERE created_at >= ?'
    args = [start.isoformat(timespec='seconds')]
    if method:
        sql += ' AND method = ?'
        args.append(method)
    return conn.execute(sql, args).fetchone()[0]

def eligible_jobs(conn: sqlite3.Connection, job_ids: Optional[List[int]]=None) -> List[Dict]:
    sql = "SELECT j.* FROM jobs j WHERE j.apply_email IS NOT NULL AND j.status = 'new' AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.company_role = j.dedupe_key)"
    args: list = []
    if job_ids:
        sql += f' AND j.id IN ({','.join('?' * len(job_ids))})'
        args += job_ids
    else:
        sql += " AND j.fit_decision = 'apply'"
    return [dict(r) for r in conn.execute(sql + ' ORDER BY j.fit_score DESC, j.id', args)]

def mark_sent(conn: sqlite3.Connection, cfg: Config, *, app_id: Optional[int]=None, job_id: Optional[int]=None, to: Optional[str]=None, subject: Optional[str]=None, message_id: Optional[str]=None, note: Optional[str]=None, actor: str='me', sent_at: Optional[str]=None, thread_id: Optional[str]=None, action: str='application.sent', details: Optional[Dict]=None) -> int:
    row = conn.execute('SELECT * FROM applications WHERE ' + ('id = ?' if app_id else 'job_id = ?'), (app_id or job_id,)).fetchone()
    if row is None:
        raise ValueError('No such application.')
    if row['state'] == 'submitted':
        raise ValueError('That application is already marked as sent.')
    now = utcnow()
    with conn:
        conn.execute("UPDATE applications SET state = 'submitted', to_address = ?, test_mode = 0, subject = COALESCE(?, subject), gmail_message_id = COALESCE(?, gmail_message_id), gmail_thread_id = COALESCE(?, gmail_thread_id), sent_at = ?, note = ?, updated_at = ? WHERE id = ?", (to or row['real_to_address'], subject, message_id, thread_id, sent_at or now, note, now, row['id']))
        conn.execute("UPDATE jobs SET status = 'applied', updated_at = ? WHERE id = ?", (now, row['job_id']))
        audit.log(conn, actor, action, 'application', row['id'], {'job_id': row['job_id'], 'to': to or row['real_to_address'], 'message_id': message_id, 'note': note, **({'thread_id': thread_id, 'sent_at': sent_at} if thread_id or sent_at else {}), **(details or {})})
    return row['id']

def redo_draft(conn: sqlite3.Connection, cfg: Config, job_id: int, *, actor: str='me', client_factory: Optional[Callable]=None) -> Dict:
    app = conn.execute('SELECT * FROM applications WHERE job_id = ?', (job_id,)).fetchone()
    if app is None:
        raise GmailError(f'Job {job_id} has no application to redo.')
    if app['state'] not in ('draft', 'blocked'):
        raise GmailError(f"Job {job_id}'s application is '{app['state']}', so it can't be redone.")
    removed = False
    if app['gmail_message_id']:
        account = cfg.gmail.primary
        factory = client_factory or (lambda c, acct: GmailIMAP(c, acct))
        with factory(cfg, account) as client:
            removed = client.delete_draft(client.drafts_mailbox(), app['gmail_message_id'])
    with conn:
        conn.execute('DELETE FROM applications WHERE id = ?', (app['id'],))
        conn.execute("UPDATE jobs SET status = 'new', updated_at = ? WHERE id = ?", (utcnow(), job_id))
        audit.log(conn, actor, 'application.redo', 'application', app['id'], {'job_id': job_id, 'old_draft_removed': removed})
    summary = create_email_drafts(conn, cfg, job_ids=[job_id], actor=actor, client_factory=client_factory)
    summary['old_draft_removed'] = removed
    return summary

def create_email_drafts(conn: sqlite3.Connection, cfg: Config, *, job_ids: Optional[List[int]]=None, dry_run: bool=False, actor: str='me', client_factory: Optional[Callable]=None) -> Dict:
    rules = load_email_rules(cfg)
    jobs = eligible_jobs(conn, job_ids)
    cap = min(cfg.per_method_caps.email, cfg.daily_cap)
    room = max(0, cap - _today_count(conn, cfg, 'email'))
    summary: Dict = {'eligible': len(jobs), 'drafted': 0, 'skipped_cap': 0, 'blocked': 0, 'dry_run': dry_run, 'items': [], 'cap': cap}
    todo = jobs[:room]
    summary['skipped_cap'] = len(jobs) - len(todo)
    if not todo:
        return summary
    account = cfg.gmail.primary if cfg.gmail else None
    cvs = {r['label']: dict(r) for r in conn.execute('SELECT * FROM cv_versions')}

    def cv_for(label: str):
        row = cvs.get(label) if label in cvs and cvs[label].get('file_path') else None
        note = None
        if row is None:
            row = cvs.get('general') if cvs.get('general', {}).get('file_path') else None
            if row and label != 'general':
                note = f"CV version '{label}' isn't uploaded yet, so the General CV is attached"
        return (row, note)
    composed = []
    from . import ai_assist as AIA
    use_ai = AIA.usable(conn, cfg, 'emails')
    for job in todo:
        comp = compose(job, rules)
        if use_ai and comp.parts:
            why = AIA.write_email(conn, cfg, job, comp)
            comp.warnings.append(why + '; the fixed template was used' if why else 'written by Claude (checked against PROFILE.md)')
        cv_row, note = cv_for(job.get('cv_label') or 'general')
        if note:
            comp.warnings.append(note)
        if cv_row and (not dry_run):
            from .cv_tune import tune
            tuned, tnote = tune(conn, cfg, job, cv_row['label'])
            if tuned:
                cv_row = tuned
            if tnote:
                comp.warnings.append(tnote)
        composed.append((job, comp, cv_row))
        summary['items'].append({'job_id': job['id'], 'subject': comp.subject, 'to': job['apply_email'], 'warnings': comp.warnings, 'body': comp.body, 'cv': cv_row['file_path'] if cv_row else None})
    if dry_run:
        return summary
    if account is None or not has_credentials(cfg.account_credentials(account)):
        raise GmailAuthError('The main Gmail account has no app password yet (secrets/gmail.env).')
    factory = client_factory or (lambda c, acct: GmailIMAP(c, acct))
    now = utcnow()
    with factory(cfg, account) as client:
        drafts_box = client.drafts_mailbox()
        for job, comp, cv_row in composed:
            real_to = job['apply_email']
            to_addr = cfg.test_mode.email_recipient if cfg.test_mode.enabled else real_to
            state, hurdle, reason, msg_id, thread_id = ('draft', None, None, None, None)
            cv_path = cv_file_path(cfg, cv_row) if cv_row else None
            if cv_path is None or not cv_path.is_file():
                state, hurdle, reason = ('blocked', 'no_cv', 'No CV file is uploaded (CVs page).')
            else:
                msg = _build_message(cfg, comp, to_addr, real_to, cv_path, cfg.cv_file_name)
                client.append_draft(drafts_box, msg.as_bytes())
                msg_id = msg['Message-ID']
                from .sent_check import thread_of
                thread_id = thread_of(client, msg_id)
            with conn:
                cur = conn.execute('INSERT INTO applications (job_id, company_role, method, state, hurdle_type, hurdle_reason, to_address, real_to_address, address_evidence, subject, body, cv_label, cv_file, warnings, gmail_account, gmail_message_id, gmail_thread_id, test_mode, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (job['id'], job['dedupe_key'], 'email', state, hurdle, reason, to_addr, real_to, address_evidence(job.get('jd_text') or '', real_to), comp.subject, comp.body, cv_row['label'] if cv_row else None, cv_row['file_path'] if cv_row else None, json.dumps(comp.warnings), account.name, msg_id, thread_id, int(cfg.test_mode.enabled), now, now))
                conn.execute("UPDATE jobs SET status = 'drafted', updated_at = ? WHERE id = ?", (now, job['id']))
                audit.log(conn, actor, 'application.email_draft', 'application', cur.lastrowid, {'job_id': job['id'], 'state': state, 'to': to_addr, 'real_to': real_to, 'subject': comp.subject, 'warnings': comp.warnings})
            summary['blocked' if state == 'blocked' else 'drafted'] += 1
    return summary

def approve_email(conn: sqlite3.Connection, cfg: Config, app_id: int, actor: str='me') -> Dict:
    row = conn.execute('SELECT a.*, j.cv_label AS job_cv FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.id = ?', (app_id,)).fetchone()
    if row is None or row['method'] != 'email':
        raise ValueError("That isn't an email application.")
    if row['state'] not in ('draft', 'ready'):
        raise ValueError(f'Only a draft can be approved (this one is {row['state']}).')
    cv_label, cv_file = (row['cv_label'], row['cv_file'])
    want = conn.execute('SELECT label, file_path FROM cv_versions WHERE label = ? AND file_path IS NOT NULL', (row['job_cv'] or 'general',)).fetchone()
    if want and cv_file_path(cfg, want).is_file():
        cv_label, cv_file = (want['label'], want['file_path'])
    old = json.loads(row['warnings'] or '[]')
    now = utcnow()
    with conn:
        conn.execute("UPDATE applications SET warnings = '[]', cv_label = ?, cv_file = ?, note = 'approved by you', updated_at = ? WHERE id = ?", (cv_label, cv_file, now, app_id))
        audit.log(conn, actor, 'application.approved', 'application', app_id, {'cleared_warnings': old, 'cv_label': cv_label})
    return {'cv_label': cv_label, 'cleared': old}
