from __future__ import annotations
import queue
import threading
import traceback
from typing import Dict, List, Optional
from ..config import Config
from ..db import connect

class FormWorker:

    def __init__(self, cfg: Config, run=None):
        from .runner import run_form
        self.cfg = cfg
        self.run = run or run_form
        self.q: 'queue.Queue' = queue.Queue()
        self.current: Optional[Dict] = None
        self.last: List[Dict] = []
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.extra: List[int] = []
        self.batch_ids: List[int] = []

    def add(self, job_id: int, *, keep_open: bool, trigger: str='me') -> str:
        with self._lock:
            waiting = [t for t in list(self.q.queue)]
            if any((t['job_id'] == job_id for t in waiting)) or (self.current and self.current['job_id'] == job_id):
                return 'already queued'
            self.q.put({'job_id': job_id, 'keep_open': keep_open, 'trigger': trigger})
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name='job-assistant-forms', daemon=True)
                self._thread.start()
        return 'queued'

    def add_batch(self, job_ids: List[int]) -> str:
        with self._lock:
            if self.current and self.current.get('batch_you') is not None:
                have = {x[0] if isinstance(x, tuple) else x for x in self.extra}
                new = [j for j in job_ids if j not in self.batch_ids and j not in have]
                self.extra.extend(new)
                self.batch_ids.extend(new)
                self.current['stop'] = False
                return 'added'
            self.q.put({'batch_you': list(job_ids), 'job_id': None, 'keep_open': True, 'trigger': 'you'})
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name='job-assistant-forms', daemon=True)
                self._thread.start()
        return 'queued'

    def add_paste(self, job_id: int) -> str:
        with self._lock:
            if self.current and self.current.get('batch_you') is not None:
                self.extra.insert(0, (job_id, 'paste'))
                if job_id not in self.batch_ids:
                    self.batch_ids.append(job_id)
                self.current['stop'] = False
                return 'opening in the forms window'
            task = {'batch_you': [(job_id, 'paste')], 'job_id': None, 'keep_open': True, 'trigger': 'paste'}
            with self.q.mutex:
                self.q.queue.appendleft(task)
                self.q.not_empty.notify()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name='job-assistant-forms', daemon=True)
                self._thread.start()
            return 'opening now' if self.current is None else 'opens as soon as the form on screen is closed'

    def busy_ids(self) -> set:
        with self._lock:
            ids = set(self.batch_ids) | {x[0] if isinstance(x, tuple) else x for x in self.extra}
            for t in list(self.q.queue):
                ids |= {x[0] if isinstance(x, tuple) else x for x in t.get('batch_you') or []}
                if t.get('job_id'):
                    ids.add(t['job_id'])
            if self.current and self.current.get('job_id'):
                ids.add(self.current['job_id'])
        return ids

    def stop(self) -> int:
        with self._lock:
            n = len(self.extra) + sum((len(t.get('batch_you') or [1]) for t in list(self.q.queue)))
            self.extra.clear()
            while True:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    break
            if self.current and self.current.get('batch_you') is not None:
                self.current['stop'] = True
        return n

    def _more(self) -> List[int]:
        with self._lock:
            got, self.extra = (list(self.extra), [])
        return got

    def open(self, url: str) -> str:
        with self._lock:
            self.q.put({'open_url': url, 'job_id': None, 'keep_open': True, 'trigger': 'me'})
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name='job-assistant-forms', daemon=True)
                self._thread.start()
        return 'queued'

    def status(self) -> Dict:
        return {'current': self.current, 'waiting': len(self.q.queue), 'last': self.last[-5:]}

    def _loop(self) -> None:
        while True:
            try:
                task = self.q.get(timeout=2)
            except queue.Empty:
                return
            self.current = task
            if task.get('batch_you') is not None:
                from .runner import fill_all_for_you
                ids = task['batch_you']
                with self._lock:
                    self.batch_ids = [x[0] if isinstance(x, tuple) else x for x in ids]

                def progress(i, n, _t=task):
                    _t['progress'] = f'{i}/{n} filled'
                    _t['filled'], _t['total'] = (i, n)
                try:
                    r = fill_all_for_you(self.cfg, ids, on_progress=progress, more=self._more, stop=lambda _t=task: bool(_t.get('stop')))
                    self.last.append({'job_id': None, 'status': 'batch', **{k: v for k, v in r.items() if k != 'errors'}, 'error': '; '.join(r['errors'])[:200] or None})
                except Exception as exc:
                    self.last.append({'job_id': None, 'status': 'error', 'error': str(exc)[:200]})
                with self._lock:
                    self.batch_ids, self.extra = ([], [])
                self.current = None
                continue
            if task.get('open_url'):
                from .runner import open_browser
                try:
                    open_browser(self.cfg, task['open_url'])
                except Exception as exc:
                    self.last.append({'job_id': None, 'status': 'error', 'error': str(exc)[:200]})
                self.current = None
                continue
            conn = connect(self.cfg.db_path)
            try:
                r = self.run(conn, self.cfg, task['job_id'], actor='me', trigger=task['trigger'], keep_open=task['keep_open'])
                self.last.append({'job_id': task['job_id'], 'status': r.get('status'), 'hurdle': r.get('hurdle')})
            except Exception as exc:
                self.last.append({'job_id': task['job_id'], 'status': 'error', 'error': str(exc)[:200]})
                from ..scheduler import _log_line
                _log_line(self.cfg, 'form run failed: ' + traceback.format_exc().replace('\n', ' | '))
            finally:
                conn.close()
                self.current = None
