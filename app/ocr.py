from __future__ import annotations
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple
from .config import Config
ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'tools' / 'ocr.swift'
IMAGE_TYPES = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/heic': '.heic', 'image/heif': '.heic', 'image/webp': '.webp', 'image/gif': '.gif', 'image/tiff': '.tiff'}
MAX_IMAGE_BYTES = 15000000

class OCRUnavailable(Exception):
    pass

def binary(cfg: Config) -> Path:
    out = cfg.db_path.parent / 'cache' / 'jarbis-ocr'
    if out.exists() and out.stat().st_mtime >= SOURCE.stat().st_mtime:
        return out
    swiftc = shutil.which('swiftc')
    if sys.platform != 'darwin':
        raise OCRUnavailable("reading screenshots works on a Mac only, for now: paste the post's text instead")
    if not swiftc:
        raise OCRUnavailable("screenshots can't be read: the Mac's Swift compiler (Xcode command line tools) isn't installed")
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([swiftc, '-O', str(SOURCE), '-o', str(out)], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not out.exists():
        raise OCRUnavailable("couldn't build the screenshot reader: " + (r.stderr or '').strip()[-300:])
    return out

def read_image(cfg: Config, data: bytes, content_type: str='image/png') -> Tuple[str, Optional[str]]:
    if len(data) > MAX_IMAGE_BYTES:
        return ('', 'the image is too large to read')
    try:
        exe = binary(cfg)
    except OCRUnavailable as exc:
        return ('', str(exc))
    suffix = IMAGE_TYPES.get((content_type or '').lower(), '.png')
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ('shot' + suffix)
        p.write_bytes(data)
        try:
            r = subprocess.run([str(exe), str(p)], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return ('', 'reading the screenshot took too long')
    if r.returncode != 0:
        return ('', "the screenshot couldn't be read (" + (r.stderr or '').strip()[:120] + ')')
    return (r.stdout.strip(), None)
