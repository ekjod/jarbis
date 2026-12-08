from __future__ import annotations
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import List, Tuple
from pypdf import PdfReader
from . import audit
from .config import Config
from .db import utcnow
MAX_CV_BYTES = 15 * 1024 * 1024

class CVError(ValueError):
    pass

def safe_name(name: str) -> str:
    name = Path(name or 'cv.pdf').name
    cleaned = re.sub('[^A-Za-z0-9._-]+', '_', name).strip('._') or 'cv.pdf'
    return cleaned if cleaned.lower().endswith('.pdf') else cleaned + '.pdf'

def extract_pdf_text(path: Path) -> Tuple[str, int]:
    reader = PdfReader(str(path))
    text = '\n'.join((page.extract_text() or '' for page in reader.pages))
    return (text.strip(), len(reader.pages))

def store_cv(conn: sqlite3.Connection, cfg: Config, label: str, data: bytes, original_name: str, actor: str='me') -> dict:
    row = conn.execute('SELECT * FROM cv_versions WHERE label = ?', (label,)).fetchone()
    if row is None:
        raise CVError(f'Unknown CV version: {label}')
    if not data:
        raise CVError('The file is empty.')
    if len(data) > MAX_CV_BYTES:
        raise CVError('The file is larger than 15 MB.')
    if not data.startswith(b'%PDF'):
        raise CVError('Only PDF files can be uploaded.')
    stored_as = safe_name(row['file_name'] or original_name)
    cfg.cvs_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.cvs_dir / stored_as
    tmp = dest.with_name(dest.name + '.part')
    tmp.write_bytes(data)
    try:
        text, pages = extract_pdf_text(tmp)
    except Exception as exc:
        tmp.unlink()
        raise CVError(f'Could not read this PDF ({exc.__class__.__name__}).') from exc
    tmp.replace(dest)
    sha = hashlib.sha256(data).hexdigest()
    now = utcnow()
    with conn:
        conn.execute('UPDATE cv_versions SET original_name=?, file_path=?, sha256=?, page_count=?, text_content=?, uploaded_at=?, updated_at=? WHERE id=?', (original_name, stored_as, sha, pages, text, now, now, row['id']))
        audit.log(conn, actor, 'cv.upload', 'cv_version', row['id'], dict(label=label, original_name=original_name, stored_as=stored_as, sha256=sha, pages=pages, text_chars=len(text), replaced_sha256=row['sha256']))
    return dict(label=label, stored_as=stored_as, sha256=sha, pages=pages, text_chars=len(text))

def store_cv_from_path(conn: sqlite3.Connection, cfg: Config, label: str, path, actor: str='system') -> dict:
    p = Path(path).expanduser()
    if not p.is_file():
        raise CVError(f'No file at {p}')
    return store_cv(conn, cfg, label, p.read_bytes(), p.name, actor=actor)

def register_existing(conn: sqlite3.Connection, cfg: Config, actor: str='system') -> List[dict]:
    done = []
    rows = conn.execute('SELECT label, file_name, file_path, sha256 FROM cv_versions WHERE file_name IS NOT NULL').fetchall()
    for row in rows:
        p = cfg.cvs_dir / (row['file_path'] or row['file_name'])
        if not p.is_file():
            continue
        if row['file_path'] and row['sha256'] == hashlib.sha256(p.read_bytes()).hexdigest():
            continue
        try:
            done.append(store_cv_from_path(conn, cfg, row['label'], p, actor=actor))
        except CVError:
            continue
    return done

def cv_file_path(cfg: Config, row) -> Path:
    return cfg.cvs_dir / row['file_path']
