from __future__ import annotations
import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional
from . import audit
from .config import CONFIG_ENV, load_config
from .cvs import CVError, register_existing, store_cv_from_path
from .db import connect, migrate, table_counts
from .profile_seed import AlreadySeeded, profile_is_seeded, seed_profile
from .mail.imap_client import GmailAuthError, GmailError, GmailIMAP, gmail_query, has_credentials

def _print_status(conn) -> None:
    c = table_counts(conn)
    print(f'  profile items : {c['profile_items']} ({c['verified_profile_items']} verified)')
    print(f'  facts         : {c['facts']}')
    print(f'  answers       : {c['answers']}')
    print(f'  CV versions   : {c['cv_versions']} ({c['cvs_uploaded']} with a file)')
    for row in conn.execute('SELECT label, display_name, file_path FROM cv_versions ORDER BY id'):
        print(f'    - {row['label']:<10} {row['display_name']:<28} {row['file_path'] or 'not uploaded'}')
    print(f'  audit entries : {c['audit_log']}')

def main(argv: Optional[List[str]]=None) -> int:
    ap = argparse.ArgumentParser(prog='python -m app.cli', description='Job assistant (Phase 1)')
    ap.add_argument('--config', help='path to config.yaml (default: the one next to the app)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('setup', help='create the database, import PROFILE.md, register CVs in data/cvs')
    sub.add_parser('migrate', help='apply database migrations')
    s = sub.add_parser('seed', help='import PROFILE.md')
    s.add_argument('--replace', action='store_true', help='replace existing profile rows')
    a = sub.add_parser('add-cv', help='store a CV PDF for a version')
    a.add_argument('label', help='general | salesbd | strategy | marketing')
    a.add_argument('path', help='path to the PDF')
    sub.add_parser('status', help="show what's in the database")
    g = sub.add_parser('gmail-check', help='log in to Gmail and count job-alert emails (changes nothing)')
    g.add_argument('--days', type=int)
    ss = sub.add_parser('save-samples', help='save a few raw alert emails to data/samples (read-only)')
    ss.add_argument('--per-site', type=int, default=3)
    ss.add_argument('--days', type=int, default=30)
    ss.add_argument('--query', help='a Gmail search (e.g. \'subject:("Hiring now")\') instead of the alert senders')
    sg = sub.add_parser('scan-gmail', help='read new job alerts and save the jobs')
    sg.add_argument('--days', type=int, help='look back this many days (default from config.yaml)')
    sg.add_argument('--dry-run', action='store_true', help='parse and report only; save and label nothing')
    sg.add_argument('--redo', metavar='SITE', help="read this site's alerts again (after a reader was improved)")
    sub.add_parser('score', help='(re)score every job against fit_rules.yaml')
    de = sub.add_parser('draft-emails', help='save application emails as Gmail drafts (never sends)')
    de.add_argument('--dry-run', action='store_true', help='show the emails; save nothing')
    de.add_argument('--job', type=int, action='append', help='draft for this job id (also review-list jobs)')
    de.add_argument('--redo', type=int, metavar='JOB', help="replace this job's draft (removes only the app's own draft)")
    ms = sub.add_parser('mark-sent', help="record that a job's application email was sent")
    ms.add_argument('job', type=int)
    ms.add_argument('--to')
    ms.add_argument('--subject')
    ms.add_argument('--message-id')
    ms.add_argument('--note')
    sub.add_parser('auto-run', help='one automatic run now: scan Gmail, score, save drafts')
    sub.add_parser('check-replies', help='look for replies and save follow-up drafts that are due')
    ws = sub.add_parser('web-search', help="run today's web search for posts that ask for CVs by email")
    ws.add_argument('--dry-run', action='store_true', help='search and check, but save nothing')
    cs = sub.add_parser('check-sent', help='find application drafts you sent yourself from Gmail and mark them sent (read-only in Gmail)')
    cs.add_argument('--dry-run', action='store_true', help='only list what would be marked sent')
    cp = sub.add_parser('capture', help='add a job you found yourself')
    cp.add_argument('--url', default='')
    cp.add_argument('--text', default='', help="the post's text (or @file to read it from a file)")
    for f in ('title', 'company', 'location', 'apply-email', 'apply-url'):
        cp.add_argument(f'--{f}')
    cp.add_argument('--applied', action='store_true', help="you've already applied: record it")
    ff = sub.add_parser('fill-form', help="fill a job's form in the browser (never submits)")
    ff.add_argument('job', nargs='?', type=int)
    ff.add_argument('--demo', action='store_true', help='fill two sample forms; changes nothing')
    ff.add_argument('--close', action='store_true', help='close the window when done instead of leaving it open')
    ob = sub.add_parser('open-browser', help='open the Job Assistant browser to sign in to sites by hand')
    ob.add_argument('url', nargs='?', default='https://accounts.google.com/')
    ic = sub.add_parser('import-companies', help='load the company list')
    ic.add_argument('--xlsx', help='the placement dataset (default: paths.placements_xlsx in config.yaml)')
    cc = sub.add_parser('check-careers', help='read company careers feeds now')
    cc.add_argument('--find', type=int, nargs='?', const=100000, default=None, help='first look up feeds for up to N companies that have none (all if no number)')
    cc.add_argument('--company', help='check just this company (name)')
    cc.add_argument('--again', action='store_true', help='look up feeds again for companies where none was found (instead of waiting 30 days)')
    pl = sub.add_parser('phone-link', help='save the private link your iPhone uses')
    pl.add_argument('url')
    e2 = sub.add_parser('e2e', help='run the end-to-end checks (SPEC §12)')
    e2.add_argument('--only', nargs='+', help='just these checks')
    sub.add_parser('sending', help='what auto mode would send now')
    sub.add_parser('ai-check', help="check the Claude API key and show today's spend")
    sm = sub.add_parser('set-mode', help='trial or auto')
    sm.add_argument('mode', choices=['trial', 'auto'])
    sm.add_argument('--yes', action='store_true', help="don't ask for confirmation")
    tm = sub.add_parser('test-mode', help='on or off')
    tm.add_argument('state', choices=['on', 'off'])
    tm.add_argument('--yes', action='store_true', help="don't ask for confirmation")
    su = sub.add_parser('send-summary', help="email today's summary to yourself")
    su.add_argument('--dry-run', action='store_true', help='print it; send nothing')
    v = sub.add_parser('serve', help='run the dashboard')
    v.add_argument('--host')
    v.add_argument('--port', type=int)
    v.add_argument('--reload', action='store_true', help='restart on code changes (development)')
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == 'serve':
        import uvicorn
        os.environ[CONFIG_ENV] = str(cfg.source)
        host, port = (args.host or cfg.server.host, args.port or cfg.server.port)
        print(f'Job assistant on http://{host}:{port}  (Ctrl+C to stop)')
        uvicorn.run('app.main:create_app', factory=True, host=host, port=port, reload=args.reload)
        return 0
    conn = connect(cfg.db_path)
    try:
        applied = migrate(conn)
        if applied:
            audit.log(conn, 'system', 'db.migrate', details={'applied': applied})
            conn.commit()
            print(f'Database ready at {cfg.db_path} (applied: {', '.join(applied)})')
        if args.cmd == 'migrate':
            if not applied:
                print('Database is up to date.')
        elif args.cmd == 'setup':
            if profile_is_seeded(conn):
                print("PROFILE.md already imported (use 'seed --replace' to re-import).")
            else:
                counts = seed_profile(conn, cfg.profile_md.read_text(encoding='utf-8'), actor='me')
                print(f'Imported PROFILE.md: {counts}')
            for res in register_existing(conn, cfg, actor='me'):
                print(f"Registered CV '{res['label']}' -> {res['stored_as']} ({res['pages']} page(s))")
            _print_status(conn)
        elif args.cmd == 'seed':
            try:
                counts = seed_profile(conn, cfg.profile_md.read_text(encoding='utf-8'), replace=args.replace, actor='me')
            except AlreadySeeded as exc:
                print(exc)
                return 1
            print(f'Imported PROFILE.md: {counts}')
        elif args.cmd == 'add-cv':
            try:
                res = store_cv_from_path(conn, cfg, args.label, args.path, actor='me')
            except CVError as exc:
                print(f'Could not add CV: {exc}')
                return 1
            print(f"Stored '{res['label']}' as {res['stored_as']} ({res['pages']} page(s), {res['text_chars']} characters of text)")
        elif args.cmd == 'status':
            _print_status(conn)
            print(f'  jobs          : {table_counts(conn)['jobs']} (from {table_counts(conn)['alert_emails']} alert emails)')
        elif args.cmd == 'gmail-check':
            days = args.days or cfg.gmail.lookback_days
            failed = 0
            for account in cfg.gmail.accounts:
                if not has_credentials(cfg.account_credentials(account)):
                    print(f'{account.address}: no app password yet in {account.credentials_file} (skipped)')
                    continue
                try:
                    with GmailIMAP(cfg, account) as client:
                        total = client.search(gmail_query(cfg.gmail.all_sender_terms(), days, None))
                        new = client.search(gmail_query(cfg.gmail.all_sender_terms(), days, cfg.gmail.processed_label))
                except (GmailAuthError, GmailError) as exc:
                    print(f'{account.address}: {exc}')
                    failed += 1
                    continue
                print(f'{account.address}: logged in. Job-alert emails in the last {days} days: {len(total)} ({len(new)} not yet processed).')
            if failed:
                return 1
        elif args.cmd == 'save-samples':
            out_dir = cfg.resolve('data/samples')
            out_dir.mkdir(parents=True, exist_ok=True)
            saved = 0
            for account in cfg.gmail.accounts:
                if not has_credentials(cfg.account_credentials(account)):
                    continue
                try:
                    with GmailIMAP(cfg, account) as client:
                        searches = {'query': None} if args.query else cfg.gmail.alert_senders
                        for site, terms in searches.items():
                            q = f'({args.query}) newer_than:{args.days}d' if args.query else gmail_query(terms, args.days, None)
                            uids = client.search(q)[-args.per_site:]
                            for uid, msgid, raw in client.fetch(uids):
                                (out_dir / f'{site}-{account.name}-{msgid}.eml').write_bytes(raw)
                                saved += 1
                            print(f'  {account.name:<7} {site:<12} {len(uids)} saved')
                except (GmailAuthError, GmailError) as exc:
                    print(f'{account.address}: {exc}')
            print(f'Saved {saved} sample emails to {out_dir} (nothing in Gmail was changed).')
        elif args.cmd == 'scan-gmail':
            from .discovery import scan_gmail
            try:
                s = scan_gmail(conn, cfg, days=args.days, dry_run=args.dry_run, actor='me', redo_site=args.redo)
            except (GmailAuthError, GmailError) as exc:
                print(f'Gmail: {exc}')
                return 1
            label = 'Dry run (nothing saved or labelled)' if s['dry_run'] else 'Scan complete'
            print(f'{label}: {s['emails']} alert emails · {s.get('parsed', 0)} parsed · {s.get('unknown_format', 0)} unknown format · {s.get('no_jobs', 0)} without jobs')
            if not s['dry_run']:
                print(f'  new jobs: {s['new_jobs']} · already known: {s['merged_jobs']} · labelled: {s['labelled']}')
                if s.get('redo_site'):
                    print(f'  re-read {s['redo_site']}: {s['jobs_replaced']} old job rows replaced')
            for site, d in sorted(s['by_site'].items()):
                print(f'  {site:<12} {d['emails']} emails, {d['jobs']} job cards')
            for name, err in s['account_errors'].items():
                print(f'  {name}: {err}')
            for name in s['skipped_accounts']:
                print(f'  {name}: skipped (no app password yet)')
            if s.get('scored'):
                sc = s['scored']
                print(f'  scored {sc['scored']} new jobs: {sc['apply']} apply · {sc['review']} review · {sc['skip']} skip · {sc['expired']} expired')
            if s.get('scoring_error'):
                print(f'  scoring: {s['scoring_error']}')
            if s.get('drafts'):
                d = s['drafts']
                print(f'  email drafts: {d['drafted']} saved in Gmail Drafts · {d['blocked']} blocked · {d['skipped_cap']} left for tomorrow')
            if s.get('drafts_error'):
                print(f'  email drafts: {s['drafts_error']}')
        elif args.cmd == 'mark-sent':
            from .emails import mark_sent
            try:
                mark_sent(conn, cfg, job_id=args.job, to=args.to, subject=args.subject, message_id=args.message_id, note=args.note, actor='me')
            except ValueError as exc:
                print(exc)
                return 1
            print(f'Job {args.job}: application marked as sent.')
        elif args.cmd == 'capture':
            from .capture import CaptureError, new_capture, save_capture
            text = args.text
            if text.startswith('@'):
                text = Path(text[1:]).read_text(encoding='utf-8')
            try:
                cid = new_capture(conn, cfg, kind='cli', url=args.url, text=text, fetch=not text)
                overrides = {'role_title': args.title, 'company': args.company, 'location': args.location, 'apply_email': args.apply_email, 'apply_url': args.apply_url}
                r = save_capture(conn, cfg, cid, {k: v for k, v in overrides.items() if v is not None}, applied=args.applied)
            except CaptureError as exc:
                print(exc)
                return 1
            j = r['job']
            print(f'{('Merged into' if r['merged'] else 'Saved')} job {j['id']}: {j['role_title']} · {j['company']} · fit {j['fit_score']} ({j['fit_decision']})' + (' · recorded as applied' if r['application_id'] else ''))
        elif args.cmd in ('fill-form', 'open-browser'):
            from .forms.runner import FormError, open_browser, run_form
            try:
                if args.cmd == 'open-browser':
                    open_browser(cfg, args.url)
                    print("The Job Assistant browser is open. Sign in to Google and the career sites you use, then QUIT it with Cmd+Q (closing the window isn't enough on a Mac). The sign-ins are kept for form filling.")
                    return 0
                if args.demo:
                    from .forms.demo import run_demo
                    print('Filling two sample forms. Each one stays open so you can look: close the window to go on.')
                    results = run_demo(cfg, keep_open=not args.close)
                elif args.job:
                    print("Filling the form. The window stays open for you to check and submit yourself; close it when you're done.")
                    results = [run_form(conn, cfg, args.job, keep_open=not args.close)]
                else:
                    print('Give a job number (from the Jobs page) or --demo.')
                    return 1
            except FormError as exc:
                print(exc)
                return 1
            for r in results:
                head = f'{r.get('company', '')} {r.get('role', '')}'.strip() or f'application {r.get('application_id')}'
                filled = sum((1 for f in r.get('fields', []) if f.get('status') == 'filled'))
                print(f'\n{head}: {r['status']}' + (f' ({r['hurdle']})' if r.get('hurdle') else '') + f' · {filled} fields filled · {r.get('pages', 0)} page(s) · nothing submitted')
                for f in r.get('fields', []):
                    v = f.get('value') or {'unknown': '← needs your answer', 'skipped': '(optional, left empty)', 'skip': '(left empty)', 'leave': '(left for you)', 'left': '(left for you)', 'hurdle': '(stopped here)'}.get(f['status'], f['status'])
                    print(f'  {f['label'][:60]:<60} {str(v)[:70]}')
                for n in r.get('notes', []):
                    print(f'  Before you submit: {n}')
                if r.get('action'):
                    print(f'  To do: {r['action']}')
                if r.get('error'):
                    print(f'  Error: {r['error']}')
        elif args.cmd == 'import-companies':
            from .careers.companies import import_companies
            xlsx = Path(args.xlsx).expanduser() if args.xlsx else cfg.placements_xlsx
            if not (xlsx and xlsx.exists()):
                print(f"{(xlsx.name if xlsx else 'No placement dataset')} isn't in the profile folder: only PROFILE.md companies are imported.")
            out = import_companies(conn, cfg, xlsx if xlsx and xlsx.exists() else None)
            print(f'{out['new']} new companies · {out['placements']} rows from the placement dataset · {out['profile']} PROFILE.md targets · {out['seeded']} known feeds')
            for ats, n in conn.execute('SELECT ats, COUNT(*) FROM companies GROUP BY 1 ORDER BY 2 DESC'):
                print(f'  {ats:<11} {n}')
        elif args.cmd == 'check-careers':
            from .careers.run import run_careers
            if args.again:
                with conn:
                    n = conn.execute("UPDATE companies SET detect_tried_at = NULL, ats = 'unknown' WHERE ats = 'none' AND detected_by IS DISTINCT FROM 'me'").rowcount
                print(f'{n} companies will be looked up again.')
            ids = None
            if args.company:
                row = conn.execute('SELECT id FROM companies WHERE name LIKE ? ORDER BY length(name) LIMIT 1', (f'%{args.company}%',)).fetchone()
                if row is None:
                    print(f"No company like '{args.company}' (import-companies first).")
                    return 1
                ids = [row[0]]

            def show(s):
                if s.get('tried') and (not s.get('companies')):
                    print(f'\r  looked up {s['tried']}, found {s.get('found', 0)}', end='', flush=True)
                elif s.get('companies'):
                    print(f'\r  checked {s['companies']} companies, {s.get('new', 0)} new jobs', end='', flush=True)
            r = run_careers(cfg, trigger='me', detect_limit=args.find if args.find is not None else 0, company_ids=ids, progress=show)
            print()
            print(r.get('text') or r.get('summary'))
            for it in r.get('items', []):
                if it.get('kept') or it.get('error'):
                    print(f'  {it['company'][:40]:<40} {it['ats']:<10} kept {it['kept']:>3} of {it['seen']:<4} new {it['new']:<3}' + (f' {it['error'][:70]}' if it.get('error') else ''))
        elif args.cmd == 'phone-link':
            import re as _re
            from .capture import capture_token
            url = args.url.rstrip('/')
            if not _re.match('https://[a-z0-9.-]+\\.ts\\.net$', url):
                print("That doesn't look like a Tailscale link (https://<your-mac>.<tailnet>.ts.net).")
                return 1
            text = cfg.source.read_text(encoding='utf-8')
            if _re.search('(?m)^  public_url:', text):
                text = _re.sub('(?m)^  public_url:.*$', f"  public_url: {url}   # your iPhone's private link (phone.sh)", text, count=1)
            else:
                text = _re.sub('(?m)^(server:\\s*\\n(?:  .*\\n)*?)(  port:.*\\n)', '\\1\\2' + f"  public_url: {url}   # your iPhone's private link (phone.sh)\n", text, count=1)
            cfg.source.write_text(text, encoding='utf-8')
            print(f'\nOn your iPhone (Tailscale on, signed in), open:  {url}')
            print('Add it to your home screen: Safari → Share → Add to Home Screen.')
            print(f"Then set up the 'Job Assistant' shortcut as shown on {url}/phone")
            print('Restart the dashboard once so the Phone page shows the link.')
        elif args.cmd == 'e2e':
            from .e2e import run_checks
            from . import engine as E
            print("End-to-end checks (SPEC §12). Your real jobs and applications aren't touched.")
            run_checks(cfg, args.only)
            st = E.e2e_status(conn)
            print()
            for k, v in st.items():
                print(f'  {('✓' if v['passed'] == 1 else '✗')} {v['label']}')
            print('\nAll passed: auto mode can be switched on (python -m app.cli set-mode auto).' if E.e2e_passed(conn) else '\nAuto mode stays off until every check passes.')
        elif args.cmd == 'ai-check':
            from . import llm
            key = llm.api_key(cfg)
            if not key:
                print(f'No ANTHROPIC_API_KEY in {cfg.llm.secrets_file}. Paste it there (one line: ANTHROPIC_API_KEY=sk-ant-...) and run this again.')
                return 1
            print(f'Key found ({key[:10]}…, {len(key)} characters). Asking {cfg.forms_ai.model} one tiny question…')
            try:
                data = llm.call(conn, cfg, purpose='ai_check', model=cfg.forms_ai.model, system=[{'type': 'text', 'text': 'Reply with the single word: ready'}], messages=[{'role': 'user', 'content': 'Are you there?'}], max_tokens=300)
            except llm.LLMError as exc:
                print(f"Claude isn't working yet: {exc}")
                return 1
            reply = ' '.join((b.get('text', '') for b in data.get('content', []) if b.get('type') == 'text')).strip()
            print(f'Claude answered: {reply!r}.')
            from .forms.ai import answer_page
            from .forms.answers import Context, Field
            qs = [Field('q1', 'Have you previously been employed by Kestrel Analytics in any capacity?', 'radio', True, ['Yes', 'No']), Field('q2', 'How many months of full-time work experience do you have?', 'number', True), Field('q3', 'Why Kestrel Analytics? (max 80 words)', 'textarea', True)]
            got, note = answer_page(conn, cfg, Context(job={'id': 0, 'company': 'Kestrel Analytics', 'role_title': 'Key Account Manager', 'location': 'Mumbai', 'jd_text': 'B2B key account management for retail clients.'}), qs, [])
            if note:
                print(f"Form answers aren't working yet: {note}")
                return 1
            for f in qs:
                d = got.get(f.id)
                shown = d.draft if d and d.draft else d.value if d else None
                print(f'  {f.label[:60]:<60} → {(d.action if d else 'missing')}: {str(shown)[:110]}')
            print(f'Form answers: on ({cfg.forms_ai.written_answers} for written answers).')
            print(f'Spent today: ${llm.spent_today(conn, cfg):.4f} of ${cfg.llm.daily_budget_usd:.2f}.')
        elif args.cmd == 'sending':
            from . import engine as E
            import datetime as _dt
            now = _dt.datetime.now(_dt.timezone.utc)
            done, cap = (E.sent_today(conn, cfg, now), E.caps(conn, cfg, now))
            print(f'mode: {cfg.mode} · test mode: {('on' if cfg.test_mode.enabled else 'off')} · e2e checks: {('passed' if E.e2e_passed(conn) else 'not all passed')}')
            print(f'sent today: {done['total']}/{cap['total']} (email {done['email']}/{cap['email']}, forms {done['google_form']}/{cap['google_form']}, career sites {done['ats']}/{cap['ats']})')
            for p in E.preview(conn, cfg, now, limit=40):
                v = p['verdict']
                tag = 'SEND NOW' if v.ok and (not v.waiting) else 'WAITING' if v.ok else 'HELD'
                why = v.waiting or '; '.join(v.reasons[:3])
                print(f'  {tag:<8} {p['job']['fit_score'] or 0:>3} {p['job']['company'][:28]:<28} {p['job']['role_title'][:34]:<34} {why[:90]}')
        elif args.cmd in ('set-mode', 'test-mode'):
            from . import engine as E
            if args.cmd == 'set-mode':
                if args.mode == 'auto' and (not args.yes):
                    print('Auto mode sends applications and submits forms by itself (within the caps, the send window and every rule). ' + ('Test mode is ON, so emails go only to your test address and only your sample form is submitted.' if cfg.test_mode.enabled else 'Test mode is OFF: applications go to real employers.'))
                    if input("Type 'auto' to switch it on: ").strip().lower() != 'auto':
                        print('Not changed.')
                        return 1
                try:
                    print(E.set_mode(cfg, conn, args.mode))
                except ValueError as exc:
                    print(exc)
                    return 1
            else:
                on = args.state == 'on'
                if not on and (not args.yes):
                    print('With test mode OFF, emails go to the real addresses in the job posts and real forms are submitted (when auto mode is on and every rule passes).')
                    if input("Type 'real' to turn test mode off: ").strip().lower() != 'real':
                        print('Not changed.')
                        return 1
                print(E.set_test_mode(cfg, conn, on))
            print("Restart the dashboard (Ctrl+C, then double-click 'Job Assistant.command') for it to take effect.")
        elif args.cmd == 'check-replies':
            from .scheduler import gmail_extras
            r = gmail_extras(conn, cfg, actor='me')
            if not r:
                print('No sent applications to check yet (or no app password for the main account).')
            if r.get('replies_error'):
                print(f'Gmail: {r['replies_error']}')
                return 1
            rp, fu = (r.get('replies') or {}, r.get('followups') or {})
            if rp:
                print(f'Replies: {rp['new']} new ({rp['checked']} emails looked at) {rp['by_kind'] or ''}')
            if fu:
                print(f'Follow-ups: {fu['drafted']} draft(s) saved of {fu['due']} due')
                for it in fu['items']:
                    print('-' * 60 + f'\nTo: {it['to']}\nSubject: {it['subject']}\n\n{it['body']}')
        elif args.cmd == 'web-search':
            from . import websearch as W
            r = W.run(cfg, trigger='manual', dry_run=args.dry_run)
            print(f'{r['status']}: {r.get('text') or ''}')
            for it in r.get('items', []):
                print(f'  {('KEPT ' if it['kept'] else 'skip ')} {it['why'][:60]:<60} {it['url'][:90]}')
        elif args.cmd == 'check-sent':
            from .sent_check import check_now, describe
            try:
                r = check_now(conn, cfg, actor='me', dry_run=args.dry_run)
            except (GmailAuthError, GmailError) as exc:
                print(f'Gmail: {exc}')
                return 1
            print(describe(r))
            for m in r['marked']:
                print(f'  #{m['application_id']} {m['company']} - {m['role']} -> {m['to']}: was {m['was']}, sent {m['sent_at']} (matched by {m['matched_by']}; CV attached: {m['cv_attached']})')
            if r['threads_learned']:
                print(f'  Gmail thread saved for {r['threads_learned']} draft(s) still in Drafts.')
        elif args.cmd == 'send-summary':
            from .summary import send_summary
            try:
                r = send_summary(conn, cfg, trigger='manual', dry_run=args.dry_run)
            except GmailError as exc:
                print(exc)
                return 1
            print(f'Subject: {r['subject']}\n\n{r['body']}\n')
            print('Dry run: nothing sent.' if args.dry_run else f'Sent to {r['to']}.' if r['status'] == 'sent' else f'Not sent: {r['error']}')
            if r['status'] == 'error':
                return 1
        elif args.cmd == 'auto-run':
            from .scheduler import run_cycle
            r = run_cycle(cfg, trigger='manual')
            print(f'{r['status']}: {r['summary']}')
        elif args.cmd == 'draft-emails':
            from .emails import EmailRulesError, create_email_drafts
            try:
                if args.redo:
                    from .emails import redo_draft
                    d = redo_draft(conn, cfg, args.redo, actor='me')
                    print('Old draft removed from Gmail Drafts.' if d['old_draft_removed'] else 'Old draft not found in Gmail Drafts (nothing removed there).')
                else:
                    d = create_email_drafts(conn, cfg, job_ids=args.job, dry_run=args.dry_run, actor='me')
            except (EmailRulesError, GmailAuthError, GmailError) as exc:
                print(exc)
                return 1
            for it in d['items']:
                print('=' * 70)
                print(f'job {it['job_id']} · to {it['to']} · CV {it['cv']} (attached as {cfg.cv_file_name})')
                print(f'Subject: {it['subject']}\n')
                print(it['body'])
                for w in it['warnings']:
                    print(f'  ! check: {w}')
            print('=' * 70)
            if d['dry_run']:
                print(f'Dry run: {len(d['items'])} email(s) shown, nothing saved.')
            else:
                print(f'{d['drafted']} draft(s) saved in Gmail Drafts · {d['blocked']} blocked · {d['skipped_cap']} left for tomorrow (cap {d['cap']} a day)')
        elif args.cmd == 'score':
            from .scoring import RulesError, score_jobs
            try:
                sc = score_jobs(conn, cfg, actor='me')
            except RulesError as exc:
                print(exc)
                return 1
            print(f'Scored {sc['scored']} jobs: {sc['apply']} apply · {sc['review']} review · {sc['skip']} skip · {sc['expired']} expired')
            for row in conn.execute("SELECT fit_decision, COALESCE(role_family, '-') AS f, COUNT(*) AS n FROM jobs GROUP BY 1, 2 ORDER BY 1, 3 DESC"):
                print(f'  {row['fit_decision'] or '-':<7} {row['f']:<26} {row['n']}')
    finally:
        conn.close()
    return 0
if __name__ == '__main__':
    sys.exit(main())
