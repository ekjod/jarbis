from __future__ import annotations
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Dict, Optional
import httpx
from . import audit
from .config import Config
from .db import utcnow

def _audit(conn, *args, **kwargs) -> None:
    with conn:
        audit.log(conn, *args, **kwargs)
API = 'https://api.github.com/repos/{repo}/releases/latest'
STATE_KEY = 'update.latest'
CHECK_EVERY = dt.timedelta(hours=24)
ALLOWED_HOSTS = ('github.com', 'objects.githubusercontent.com', 'release-assets.githubusercontent.com', 'codeload.github.com')
TRANSPORT = None
RUN = subprocess.Popen
STATE: Dict = {}
_lock = threading.Lock()

class UpdateError(Exception):
    pass

def release_info(cfg: Config) -> Optional[Dict]:
    try:
        d = json.loads((cfg.root / 'RELEASE.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not re.fullmatch('[A-Za-z0-9-]+/[A-Za-z0-9._-]+', str(d.get('repo') or '')) or not d.get('version'):
        return None
    return d

def _save(conn: sqlite3.Connection, value: Dict) -> None:
    with conn:
        conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (STATE_KEY, json.dumps(value), utcnow()))

def saved(conn: sqlite3.Connection) -> Dict:
    try:
        row = conn.execute('SELECT value FROM settings WHERE key = ?', (STATE_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}
    except (sqlite3.Error, ValueError):
        return {}

def status(conn: sqlite3.Connection, cfg: Config) -> Dict:
    info = release_info(cfg)
    if not info:
        return {'enabled': False}
    s = saved(conn)
    newer = bool(s.get('version') and s['version'] != info['version'] and s.get('zip_url'))
    return {'enabled': True, 'version': info['version'], 'repo': info['repo'], 'latest': s.get('version'), 'notes': s.get('notes', ''), 'checked_at': s.get('checked_at'), 'newer': newer, 'running': STATE.get('running', False), 'error': STATE.get('error') or s.get('error')}

def check(conn: sqlite3.Connection, cfg: Config) -> Dict:
    info = release_info(cfg)
    if not info:
        return {'enabled': False}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    try:
        with httpx.Client(timeout=20, transport=TRANSPORT, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'jarbis-updater'}) as h:
            r = h.get(API.format(repo=info['repo']))
        if r.status_code == 404:
            raise UpdateError('no release published yet')
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError, UpdateError) as exc:
        s = {**saved(conn), 'checked_at': now, 'error': f"couldn't check for updates: {str(exc)[:120]}"}
        _save(conn, s)
        return s
    zips = [a for a in data.get('assets') or [] if str(a.get('name', '')).endswith('.zip')]
    mine = 'Windows' if sys.platform == 'win32' else 'Mac'
    asset = next((a for a in zips if mine in str(a.get('name', ''))), None) or (zips[0] if len(zips) == 1 else None)
    s = {'version': str(data.get('tag_name') or '').lstrip('v'), 'notes': str(data.get('body') or '')[:2000], 'zip_url': asset.get('browser_download_url') if asset else None, 'checked_at': now, 'error': None}
    _save(conn, s)
    return s

def due(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None) -> bool:
    if not release_info(cfg):
        return False
    at = saved(conn).get('checked_at')
    now = now or dt.datetime.now(dt.timezone.utc)
    return not at or now - dt.datetime.fromisoformat(at) >= CHECK_EVERY

def _host_ok(url: str) -> bool:
    m = re.match('^https://([^/]+)/', url or '')
    return bool(m) and any((m.group(1) == h or m.group(1).endswith('.' + h) for h in ALLOWED_HOSTS))

def install(conn: sqlite3.Connection, cfg: Config, actor: str='me') -> str:
    s = status(conn, cfg)
    if not s.get('enabled'):
        raise UpdateError("This Jarbis doesn't update itself.")
    if not s.get('newer'):
        raise UpdateError('You already have the latest version.')
    url = saved(conn)['zip_url']
    if not _host_ok(url):
        raise UpdateError("The update isn't from GitHub, so it wasn't downloaded.")
    if not _lock.acquire(blocking=False):
        raise UpdateError('An update is already running.')
    try:
        work = cfg.root / 'data' / 'cache' / 'update'
        if work.exists():
            import shutil
            shutil.rmtree(work)
        work.mkdir(parents=True)
        z = work / 'jarbis.zip'
        with httpx.Client(timeout=300, transport=TRANSPORT, follow_redirects=True, headers={'User-Agent': 'jarbis-updater'}) as h:
            with h.stream('GET', url) as r:
                if r.status_code != 200 or not _host_ok(str(r.url)):
                    raise UpdateError(f'the download failed ({r.status_code})')
                with open(z, 'wb') as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
        with zipfile.ZipFile(z) as zf:
            for name in zf.namelist():
                if name.startswith('/') or '..' in Path(name).parts:
                    raise UpdateError("the download looks wrong, so it wasn't used")
            zf.extractall(work / 'x')
        if sys.platform == 'win32':
            found = list((work / 'x').glob('*/jarbis/installer/windows/install.ps1'))
        else:
            found = list((work / 'x').glob('*/Install Jarbis.app/Contents/Resources/jarbis/installer/install.sh'))
        if len(found) != 1:
            raise UpdateError("the download doesn't hold a Jarbis installer")
        top = next((p for p in found[0].parents if p.name == 'jarbis'))
        rel = json.loads((top / 'RELEASE.json').read_text(encoding='utf-8'))
        if rel.get('repo') != s['repo']:
            raise UpdateError('the download is for a different Jarbis')
        env = {**os.environ, 'JARBIS_HOME': str(cfg.root), 'JARBIS_NO_OPEN': '1', 'JARBIS_UPDATE': '1'}
        log = open(cfg.root / 'data' / 'logs' / 'update.log', 'a')
        if sys.platform == 'win32':
            RUN(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(found[0])], env=env, stdout=log, stderr=subprocess.STDOUT, cwd=str(cfg.root), creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
        else:
            RUN(['/bin/bash', str(found[0])], env=env, stdout=log, stderr=subprocess.STDOUT, cwd=str(cfg.root), start_new_session=True)
        STATE.update(running=True, error=None, to=rel.get('version'))
        _audit(conn, actor, 'update.started', details={'from': s['version'], 'to': rel.get('version')})
        return rel.get('version') or s.get('latest') or ''
    except UpdateError as exc:
        STATE.update(running=False, error=str(exc))
        raise
    except (httpx.HTTPError, OSError, zipfile.BadZipFile, ValueError) as exc:
        STATE.update(running=False, error=str(exc)[:200])
        raise UpdateError(f"the update didn't work: {str(exc)[:150]}")
    finally:
        _lock.release()
