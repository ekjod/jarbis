from __future__ import annotations
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Dict, Optional
from urllib import robotparser
from urllib.parse import urlsplit
import httpx
from .. import __version__
USER_AGENT = f'JobAssistant/{__version__} (personal job-search tool; reads public job feeds politely)'
NEVER = ('linkedin.com', 'naukri.com', 'iimjobs.com', 'lnkd.in')

class FeedError(Exception):
    pass

class NotFound(FeedError):
    pass

class Blocked(FeedError):
    pass

class PoliteClient:

    def __init__(self, cache_dir: Path, per_host_seconds: float=2.0, cache_hours: float=6.0, client: Optional[httpx.Client]=None, sleep=time.sleep, clock=time.monotonic):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.gap = per_host_seconds
        self.cache_s = cache_hours * 3600
        self.http = client or httpx.Client(headers={'User-Agent': USER_AGENT, 'Accept': 'application/json, text/html'}, timeout=25, follow_redirects=True)
        self._sleep, self._clock = (sleep, clock)
        self._last: Dict[str, float] = {}
        self._robots: Dict[str, Optional[robotparser.RobotFileParser]] = {}
        self._lock = threading.Lock()
        self._host_locks: Dict[str, threading.Lock] = {}
        self.requests = 0

    def _host_lock(self, host: str) -> threading.Lock:
        with self._lock:
            return self._host_locks.setdefault(host, threading.Lock())

    def _wait(self, host: str) -> None:
        last = self._last.get(host)
        gap = max(self.gap, 5.0) if host.endswith('myworkdayjobs.com') else self.gap
        if last is not None:
            delay = gap - (self._clock() - last)
            if delay > 0:
                self._sleep(delay)
        self._last[host] = self._clock()

    def _cache_path(self, key: str) -> Path:
        return self.cache_dir / (hashlib.sha256(key.encode()).hexdigest()[:32] + '.json')

    def _cached(self, key: str):
        p = self._cache_path(key)
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if time.time() - data.get('at', 0) > self.cache_s:
            return None
        return data

    def _store(self, key: str, status: int, text: str) -> None:
        if self.cache_s <= 0:
            return
        try:
            self._cache_path(key).write_text(json.dumps({'at': time.time(), 'status': status, 'text': text}), encoding='utf-8')
        except OSError:
            pass

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        host = parts.netloc.lower()
        if parts.scheme not in ('http', 'https') or any((host == d or host.endswith('.' + d) for d in NEVER)):
            return False
        if host not in self._robots:
            rp = None
            robots_url = f'{parts.scheme}://{host}/robots.txt'
            try:
                with self._host_lock(host):
                    self._wait(host)
                    r = self.http.get(robots_url)
                    self.requests += 1
                if r.status_code == 200:
                    rp = robotparser.RobotFileParser()
                    rp.parse(r.text.splitlines())
                elif r.status_code >= 500:
                    rp = robotparser.RobotFileParser()
                    rp.disallow_all = True
            except httpx.HTTPError:
                rp = None
            self._robots[host] = rp
        rp = self._robots[host]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def request(self, method: str, url: str, *, json_body: Optional[dict]=None) -> str:
        key = f'{method} {url} {(json.dumps(json_body, sort_keys=True) if json_body else '')}'
        hit = self._cached(key)
        if hit is not None:
            if hit['status'] == 404:
                raise NotFound(url)
            return hit['text']
        if not self.allowed(url):
            raise Blocked(f"robots.txt doesn't allow {urlsplit(url).netloc}")
        host = urlsplit(url).netloc.lower()
        with self._host_lock(host):
            for attempt in range(2):
                self._wait(host)
                try:
                    r = self.http.request(method, url, json=json_body)
                except httpx.HTTPError as exc:
                    raise FeedError(f'{type(exc).__name__}: {exc}') from exc
                self.requests += 1
                if r.status_code != 429 or attempt:
                    break
                try:
                    pause = min(60.0, float(r.headers.get('retry-after', '20')))
                except ValueError:
                    pause = 20.0
                self._sleep(pause)
        if r.status_code == 404:
            self._store(key, 404, '')
            raise NotFound(url)
        if r.status_code in (401, 403, 429):
            raise Blocked(f'{host} answered {r.status_code}')
        if r.status_code >= 400:
            raise FeedError(f'{host} answered {r.status_code}')
        text = r.text[:40000000]
        self._store(key, r.status_code, text)
        return text

    def get_json(self, url: str):
        try:
            return json.loads(self.request('GET', url))
        except ValueError as exc:
            raise FeedError(f"{urlsplit(url).netloc} didn't return JSON") from exc

    def post_json(self, url: str, body: dict):
        try:
            return json.loads(self.request('POST', url, json_body=body))
        except ValueError as exc:
            raise FeedError(f"{urlsplit(url).netloc} didn't return JSON") from exc

    def get_text(self, url: str) -> str:
        return self.request('GET', url)
