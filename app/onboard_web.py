from __future__ import annotations
import imaplib
import os
import re
import sqlite3
from pathlib import Path
from typing import Callable
from urllib.parse import quote
from fastapi import Depends, File, Request, UploadFile
from . import audit
from . import onboard as O
from .config import Config

def _audit(conn, *args, **kwargs) -> None:
    with conn:
        audit.log(conn, *args, **kwargs)
CORE_FEATURES = ('form_answers', 'scoring', 'cv_choice', 'inbox_posts', 'alert_emails', 'emails', 'consent', 'cv_tuning')
TEST_TOOL = {'name': 'ok', 'description': "Say you're working.", 'input_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']}}

def imap_login(host: str, address: str, password: str) -> None:
    m = imaplib.IMAP4_SSL(host, timeout=20)
    try:
        m.login(address, password)
    finally:
        try:
            m.logout()
        except Exception:
            pass

def register(app, cfg: Config, render: Callable, redirect: Callable, get_conn: Callable, open_conn: Callable) -> None:

    def back(msg: str='', error: str='', anchor: str='') -> object:
        q = '?msg=' + quote(msg) if msg else '?error=' + quote(error) if error else ''
        return redirect('/setup' + q + ('#' + anchor if anchor else ''))

    def ai_state(conn) -> dict:
        from . import ai_assist as AIA, ai_connect
        v = ai_connect.view(conn, cfg)
        v['chosen'] = all((AIA.mode(conn, cfg, f) == 'on' for f in ('form_answers', 'emails'))) and (not v['problem'])
        return v

    @app.get('/setup')
    def setup_page(request: Request, msg: str='', error: str='', conn: sqlite3.Connection=Depends(get_conn)):
        st = O.state(cfg)
        ext = cfg.root / 'chrome-extension'
        return render(request, 'setup.html', st=st, aic=ai_state(conn), msg=msg, error=error, ext_dir=str(ext), gmail_addr=cfg.gmail.primary.address if cfg.gmail else '', has_gmail_config=cfg.gmail is not None, person_name=_person_name())

    def _person_name() -> str:
        try:
            return cfg.person.name
        except Exception:
            return ''

    @app.post('/setup/ai')
    async def setup_ai(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from . import ai_assist as AIA, ai_connect
        form = await request.form()
        ok, msg = ai_connect.from_form(conn, cfg, form)
        _audit(conn, 'me', 'setup.ai', details={'kind': form.get('kind'), 'ok': ok})
        if not ok:
            return back(error=msg + ' Then press Save and test again.', anchor='ai')
        for f in CORE_FEATURES:
            AIA.set_mode(conn, f, 'on')
        ok, msg = ai_connect.test(conn, cfg)
        return back(msg=msg, anchor='cv') if ok else back(error=f"Saved, but the test didn't work: {msg}", anchor='ai')

    @app.post('/setup/cv')
    async def setup_cv(file: UploadFile=File(...)):
        data = await file.read()
        try:
            O.save_cv(cfg, data, file.filename or 'cv.pdf')
        except O.SetupError as exc:
            return back(error=str(exc), anchor='cv')
        O.draft_in_background(cfg, open_conn)
        return back(msg='CV read. Claude is copying its lines out for you to check (about a minute).', anchor='cv')

    @app.post('/setup/draft')
    def setup_redraft():
        if not O.can_write(cfg):
            return back(error="This Jarbis already has a profile, so setup won't change it.")
        O.draft_in_background(cfg, open_conn)
        return back(msg='Claude is reading your CV again.', anchor='cv')

    @app.get('/setup/facts')
    def setup_facts(request: Request, error: str=''):
        saved = O._read(cfg, 'draft.json')
        if not saved.get('draft'):
            return back(error="Upload your CV first; Claude's draft isn't ready yet.", anchor='cv')
        rows = O.fact_rows(saved['draft'], saved.get('cv_text', ''))
        groups: dict = {}
        for r in rows:
            groups.setdefault(r['group'], []).append(r)
        return render(request, 'setup_facts.html', groups=groups, rows=rows, error=error, flagged=sum((1 for r in rows if not r['found'])), can_write=O.can_write(cfg))

    @app.post('/setup/facts')
    async def setup_facts_save(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        form = await request.form()
        kept = {k: str(form.get('val:' + k) or '') for k in form.getlist('keep')}
        try:
            O.confirm(cfg, conn, kept)
        except O.SetupError as exc:
            return redirect('/setup/facts?error=' + quote(str(exc)))
        return redirect('/setup/details')

    @app.get('/setup/details')
    def setup_details(request: Request, error: str=''):
        facts = O._read(cfg, 'facts.json')
        if not facts:
            return back(error='Check your facts first.', anchor='cv')
        saved = O._read(cfg, 'details.json')
        values = {**O.suggestions(facts), **{k: v for k, v in saved.items() if v}}
        return render(request, 'setup_details.html', questions=O.QUESTIONS, families=O.FAMILIES, values=values, error=error, can_write=O.can_write(cfg), suggested=O.suggestions(facts))

    @app.post('/setup/details')
    async def setup_details_save(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        form = await request.form()
        data = {k: form.get(k) for k in O.KEYS}
        data['families'] = form.getlist('families')
        try:
            O.save_details(cfg, conn, data)
        except O.SetupError as exc:
            return redirect('/setup/details?error=' + quote(str(exc)))
        return back(msg='Answers saved. Now create your profile.', anchor='create')

    @app.post('/setup/create')
    def setup_create(conn: sqlite3.Connection=Depends(get_conn)):
        try:
            out = O.write_profile(cfg, conn)
        except O.SetupError as exc:
            return back(error=str(exc), anchor='create')
        if cfg.cv_file_name == 'CV.pdf':
            cfg.cv_file_name = cfg.person.cv_file_name
        return back(msg=f'Your profile is made ({len(out['files'])} files) and your CV is stored as General.', anchor='gmail')

    @app.post('/setup/gmail')
    async def setup_gmail(request: Request, conn: sqlite3.Connection=Depends(get_conn)):
        from .config_edit import ConfigEditError, set_value
        form = await request.form()
        if cfg.gmail is None:
            return back(error="This Jarbis's config.yaml has no Gmail section yet.", anchor='gmail')
        cred = cfg.gmail_credentials
        address = str(form.get('address') or '').strip().lower()
        password = re.sub('\\s+', '', str(form.get('app_password') or ''))
        if cred.is_file():
            try:
                from .mail.imap_client import read_credentials
                addr, pw = read_credentials(cred)
                imap_login(cfg.gmail.imap_host, addr, pw)
            except Exception as exc:
                return back(error=f"Gmail didn't accept the saved app password: {str(exc)[:150]}", anchor='gmail')
            return back(msg=f'Gmail is connected ({addr}).', anchor='extension')
        if not re.fullmatch('[a-z0-9._%+-]+@(gmail|googlemail)\\.com', address):
            return back(error='Enter your Gmail address (…@gmail.com).', anchor='gmail')
        if not re.fullmatch('[a-z]{16}', password):
            return back(error='An app password is 16 letters (Google shows it in four groups of four).', anchor='gmail')
        try:
            imap_login(cfg.gmail.imap_host, address, password)
        except Exception as exc:
            return back(error=f"Gmail didn't accept that address and app password. Check both and try again ({str(exc)[:120]}).", anchor='gmail')
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text(f'GMAIL_ADDRESS={address}\nGMAIL_APP_PASSWORD={password}\n', encoding='utf-8')
        os.chmod(cred, 384)
        if cfg.source:
            try:
                for key in ('addresses.send_from', 'addresses.daily_summary_to', 'gmail.accounts.0.address', 'test_mode.email_recipient'):
                    set_value(cfg.source, key, address)
            except ConfigEditError as exc:
                return back(error=f"Gmail works, but config.yaml couldn't be updated: {exc}", anchor='gmail')
        cfg.addresses.send_from = cfg.addresses.daily_summary_to = address
        cfg.gmail.accounts[0].address = address
        cfg.test_mode.email_recipient = address
        _audit(conn, 'me', 'setup.gmail', details={'address': address})
        return back(msg=f'Gmail is connected ({address}). Test emails go to this address too.', anchor='extension')
