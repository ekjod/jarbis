from __future__ import annotations
import datetime as dt
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

class PersonError(Exception):
    pass

class _Loose(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)

class Education(_Loose):
    title: str
    dates: str = ''
    org: str = ''
    coursework: str = ''

class ReviewCompanies(_Loose):
    pattern: str = ''
    why: str = 'this company is on the review list'

class Check(_Loose):
    if_: str = Field('', alias='if')
    bad: str = ''
    needs: str = ''
    pattern: str = ''
    problem: str

class EmailChecks(_Loose):
    intro_must_name: str = ''
    never: List[Check] = []
    bullets: List[Check] = []

class Specialisation(_Loose):
    full: str = ''
    parts: List[str] = []

class ClaudeText(_Loose):
    about: str = ''
    scoring: str = ''
    email_intro: str = ''
    email_bullets: str = ''
    email_wording: str = ''
    form_wording: str = ''
    dropdown_examples: str = '"the college\'s short name", "the city") and `value` (the option text you expect)'
    suggest_wording: str = ''
DETAIL_KEYS = ('notice', 'current_ctc', 'expected_ctc', 'location', 'experience', 'linkedin')

class Person(_Loose):
    name: str
    first_name: str = ''
    pronouns: str = 'they'
    email: str = ''
    phone: str = ''
    city: str = ''
    location: str = ''
    linkedin: str = ''
    birth_date: Optional[dt.date] = None
    college: str = ''
    education: List[Education] = []
    languages: List[str] = []
    expected_ctc_default: float = 0
    sponsorship_abroad: str = ''
    experience_months: Optional[int] = None
    experience_text: str = ''
    specialisation: Specialisation = Specialisation()
    review_companies: ReviewCompanies = ReviewCompanies()
    email_details: Dict[str, str] = {}
    placeholders: Dict[str, str] = {}
    email_checks: EmailChecks = EmailChecks()
    claude: ClaudeText = ClaudeText()

    @property
    def first(self) -> str:
        return self.first_name or self.name.split()[0]

    @property
    def cv_file_name(self) -> str:
        parts = [re.sub('[^A-Za-z0-9]', '', w) for w in self.name.split()]
        parts = [p for p in parts if p]
        return (''.join([parts[0], parts[-1]] if len(parts) > 1 else parts) or 'CV') + '.pdf'

    @property
    def contact(self) -> List[str]:
        out = [x for x in (self.email, self.phone, self.city) if x]
        if self.linkedin:
            out.append(f'LinkedIn: {self.linkedin}')
        return out

    def say(self, text: str) -> str:
        if self.pronouns == 'he':
            return text
        she = self.pronouns == 'she'
        words = {'he': 'she' if she else 'they', 'his': 'her' if she else 'their', 'him': 'her' if she else 'them', 'himself': 'herself' if she else 'themselves', "he's": "she's" if she else "they're"}

        def swap(m):
            w = m.group(0)
            out = words[w.lower()]
            return out[0].upper() + out[1:] if w[0].isupper() else out
        return re.sub("\\b(?:he's|himself|he|his|him)\\b", swap, text, flags=re.I)

    def details(self) -> List[Tuple[str, str]]:
        return [(k, self.email_details[k]) for k in DETAIL_KEYS if self.email_details.get(k)]

    def review_company(self, company: str) -> Optional[str]:
        p = self.review_companies.pattern
        if p and re.search(p, company or '', re.I):
            return self.review_companies.why
        return None
_cache: Dict[Path, Tuple[float, Person]] = {}
_lock = threading.Lock()

def load(path: Path) -> Person:
    path = Path(path)
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise PersonError(f'{path.name} is missing from the profile folder ({path.parent})') from exc
    with _lock:
        hit = _cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        person = Person(**data)
    except (OSError, yaml.YAMLError, ValidationError, TypeError) as exc:
        raise PersonError(f'{path.name} has a problem: {exc}') from exc
    with _lock:
        _cache[path] = (mtime, person)
    return person
