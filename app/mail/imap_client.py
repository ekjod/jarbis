from __future__ import annotations
import imaplib
import re
import ssl
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from ..config import Config

class GmailAuthError(Exception):
    pass

class GmailError(Exception):
    pass

class GmailConnectionError(GmailError):
    pass

def read_credentials(path: Path) -> Tuple[str, str]:
    if not path or not Path(path).is_file():
        raise GmailAuthError(f'No credentials file at {path}. Create it with GMAIL_ADDRESS and GMAIL_APP_PASSWORD.')
    values: Dict[str, str] = {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    address = values.get('GMAIL_ADDRESS', '')
    password = values.get('GMAIL_APP_PASSWORD', '').replace(' ', '')
    if not address or not password:
        raise GmailAuthError('secrets/gmail.env needs both GMAIL_ADDRESS and GMAIL_APP_PASSWORD.')
    return (address, password)

def has_credentials(path: Optional[Path]) -> bool:
    try:
        read_credentials(path)
        return True
    except GmailAuthError:
        return False

def gmail_query(senders: List[str], days: int, processed_label: Optional[str]) -> str:
    froms = ' OR '.join(senders)
    q = f'from:({froms}) newer_than:{days}d'
    if processed_label:
        q += ' -label:' + re.sub('[/\\s]+', '-', processed_label.lower())
    return q
_MSGID = re.compile(b'X-GM-MSGID (\\d+)')
_UID = re.compile(b'UID (\\d+)')
_THRID = re.compile(b'X-GM-THRID (\\d+)')

def parse_labels(head: bytes) -> List[str]:
    text = head.decode('utf-8', errors='replace')
    start = text.find('X-GM-LABELS (')
    if start < 0:
        return []
    i, out, cur, quoted = (start + len('X-GM-LABELS ('), [], '', False)
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == '\\' and i + 1 < len(text):
                cur += text[i + 1]
                i += 2
                continue
            if ch == '"':
                quoted = False
                out.append(cur)
                cur = ''
            else:
                cur += ch
        elif ch == '"':
            quoted = True
        elif ch in ' )':
            if cur:
                out.append(cur)
                cur = ''
            if ch == ')':
                break
        else:
            cur += ch
        i += 1
    return out

def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx

class GmailIMAP:

    def __init__(self, cfg: Config, account=None, imap_factory=None):
        if cfg.gmail is None:
            raise GmailError('config.yaml has no gmail section.')
        self.cfg = cfg
        self.account = account or cfg.gmail.primary
        self._factory = imap_factory or (lambda host: imaplib.IMAP4_SSL(host, 993, ssl_context=_ssl_context(), timeout=60))
        self.M = None
        self.mailbox: Optional[str] = None

    def __enter__(self) -> 'GmailIMAP':
        address, password = read_credentials(self.cfg.account_credentials(self.account))
        try:
            self.M = self._factory(self.cfg.gmail.imap_host)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise GmailConnectionError(f'Could not reach {self.cfg.gmail.imap_host}: {exc}') from exc
        try:
            self.M.login(address, password)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise GmailConnectionError(f'The connection to Gmail ({address}) dropped while logging in: {exc}') from exc
        except imaplib.IMAP4.error as exc:
            raise GmailAuthError(f'Gmail refused the login for {address}. Check that 2-Step Verification is on and that the app password in {self.account.credentials_file} is correct (create a new one at myaccount.google.com/apppasswords).') from exc
        self.mailbox = self._all_mail_name()
        typ, _ = self._do('opening the mailbox', self.M.select, self._quote(self.mailbox), readonly=False)
        if typ != 'OK':
            raise GmailError(f'Could not open {self.mailbox}')
        return self

    def _do(self, what: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise GmailConnectionError(f'The connection to Gmail ({self.account.address}) dropped while {what}: {exc}') from exc
        except imaplib.IMAP4.error as exc:
            raise GmailError(f'Gmail refused a request while {what} ({self.account.address}): {exc}') from exc

    def __exit__(self, *exc) -> None:
        try:
            if self.M is not None:
                try:
                    self.M.close()
                except Exception:
                    pass
                self.M.logout()
        except Exception:
            pass

    @staticmethod
    def _quote(name: str) -> str:
        return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def _all_mail_name(self) -> str:
        typ, data = self._do('listing folders', self.M.list)
        if typ == 'OK':
            for raw in data or []:
                line = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
                if '\\All' in line:
                    m = re.search('"([^"]+)"\\s*$', line) or re.search('(\\S+)\\s*$', line)
                    if m:
                        return m.group(1)
        return '[Gmail]/All Mail'

    def search(self, query: str) -> List[str]:
        typ, data = self._do('searching', self.M.uid, 'SEARCH', 'X-GM-RAW', self._quote(query))
        if typ != 'OK':
            raise GmailError(f'Gmail search failed: {data!r}')
        return [u.decode() for u in (data[0] or b'').split()] if data else []

    def search_criteria(self, *criteria: str) -> List[str]:
        typ, data = self._do('searching', self.M.uid, 'SEARCH', *criteria)
        if typ != 'OK':
            raise GmailError(f'Gmail search failed: {data!r}')
        return [u.decode() for u in (data[0] or b'').split()] if data else []

    def fetch(self, uids: List[str], batch: int=25) -> Iterator[Tuple[str, str, bytes]]:
        for i in range(0, len(uids), batch):
            chunk = ','.join(uids[i:i + batch])
            typ, data = self._do('reading emails', self.M.uid, 'FETCH', chunk, '(UID X-GM-MSGID BODY.PEEK[])')
            if typ != 'OK':
                raise GmailError(f'Fetch failed for {chunk}')
            for item in data or []:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                head, raw = (item[0], item[1])
                m_id, m_uid = (_MSGID.search(head), _UID.search(head))
                if m_id and m_uid:
                    yield (m_uid.group(1).decode(), m_id.group(1).decode(), raw)

    def fetch_full(self, uids: List[str], batch: int=10) -> Iterator[Dict]:
        for i in range(0, len(uids), batch):
            chunk = ','.join(uids[i:i + batch])
            typ, data = self._do('reading emails', self.M.uid, 'FETCH', chunk, '(UID X-GM-MSGID X-GM-THRID X-GM-LABELS BODY.PEEK[])')
            if typ != 'OK':
                raise GmailError(f'Fetch failed for {chunk}')
            for item in data or []:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                head, raw = (item[0], item[1])
                m_id, m_uid, m_thr = (_MSGID.search(head), _UID.search(head), _THRID.search(head))
                if not (m_id and m_uid):
                    continue
                yield {'uid': m_uid.group(1).decode(), 'gmail_msgid': m_id.group(1).decode(), 'thread_id': m_thr.group(1).decode() if m_thr else None, 'labels': parse_labels(head), 'raw': raw}

    def drafts_mailbox(self) -> str:
        typ, data = self._do('listing folders', self.M.list)
        if typ == 'OK':
            for raw in data or []:
                line = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
                if '\\Drafts' in line:
                    m = re.search('"([^"]+)"\\s*$', line) or re.search('(\\S+)\\s*$', line)
                    if m:
                        return m.group(1)
        return '[Gmail]/Drafts'

    def append_draft(self, mailbox: str, raw: bytes) -> None:
        typ, data = self._do('saving a draft', self.M.append, self._quote(mailbox), '(\\Draft)', imaplib.Time2Internaldate(time.time()), raw)
        if typ != 'OK':
            raise GmailError(f'Could not save the draft: {data!r}')

    def delete_draft(self, mailbox: str, message_id: str) -> bool:
        if not message_id:
            return False
        typ, _ = self._do('opening Drafts', self.M.select, self._quote(mailbox), readonly=False)
        if typ != 'OK':
            raise GmailError(f'Could not open {mailbox}')
        try:
            typ, data = self._do('looking for the draft', self.M.uid, 'SEARCH', 'X-GM-RAW', self._quote('rfc822msgid:' + message_id.strip('<>')))
            uids = [u.decode() for u in (data[0] or b'').split()] if typ == 'OK' and data else []
            if len(uids) != 1:
                return False
            self._do('removing the old draft', self.M.uid, 'STORE', uids[0], '+FLAGS', '(\\Deleted)')
            self._do('removing the old draft', self.M.expunge)
            return True
        finally:
            try:
                self.M.select(self._quote(self.mailbox), readonly=False)
            except Exception:
                pass

    def ensure_label(self, label: str) -> None:
        typ, data = self._do('creating the label', self.M.create, self._quote(label))
        if typ != 'OK' and (not any((b'exist' in (d or b'').lower() for d in data or [] if isinstance(d, bytes)))):
            raise GmailError(f'Could not create label {label}: {data!r}')

    def add_label(self, uids: List[str], label: str) -> None:
        if not uids:
            return
        typ, data = self._do('labelling emails', self.M.uid, 'STORE', ','.join(uids), '+X-GM-LABELS', '(' + self._quote(label) + ')')
        if typ != 'OK':
            raise GmailError(f'Could not add label {label}: {data!r}')
