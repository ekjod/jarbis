from __future__ import annotations
import datetime as dt
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Optional

@dataclass
class AlertEmail:
    gmail_msgid: str
    uid: Optional[str]
    message_id: Optional[str]
    sender: str
    sender_name: str
    subject: str
    date: dt.datetime
    html: str
    text: str

def parse_email(raw: bytes, gmail_msgid: Optional[str]=None, uid: Optional[str]=None) -> AlertEmail:
    msg = message_from_bytes(raw, policy=policy.default)
    html = text = ''
    for part in msg.walk():
        if part.get_content_maintype() == 'multipart' or part.get_content_disposition() == 'attachment':
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            payload = part.get_payload(decode=True) or b''
            content = payload.decode('utf-8', errors='replace')
        if ctype == 'text/html' and (not html):
            html = content
        elif ctype == 'text/plain' and (not text):
            text = content
    name, addr = parseaddr(str(msg.get('From', '')))
    try:
        date = parsedate_to_datetime(str(msg.get('Date')))
        date = date.replace(tzinfo=dt.timezone.utc) if date.tzinfo is None else date.astimezone(dt.timezone.utc)
    except (TypeError, ValueError):
        date = dt.datetime.now(dt.timezone.utc)
    message_id = str(msg.get('Message-ID', '')).strip() or None
    return AlertEmail(gmail_msgid=gmail_msgid or message_id or f'local-{hash(raw)}', uid=uid, message_id=message_id, sender=addr.lower(), sender_name=name, subject=str(msg.get('Subject', '')), date=date, html=html, text=text)
