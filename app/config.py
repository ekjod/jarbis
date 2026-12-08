from __future__ import annotations
import datetime as dt
import os
import re
from pathlib import Path
from typing import Dict, List, Literal, Optional, Union
import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_ENV = 'JOB_ASSISTANT_CONFIG'
_DAYS = {'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'}

class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')

class Window(_Strict):
    days: List[str] = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat']
    hours: str = '09:30-18:30'

    @field_validator('days')
    @classmethod
    def _days(cls, v: List[str]) -> List[str]:
        bad = [d for d in v if d not in _DAYS]
        if bad:
            raise ValueError(f'unknown day(s): {bad}')
        return v

    @field_validator('hours')
    @classmethod
    def _hours(cls, v: str) -> str:
        try:
            start, end = v.split('-')
            for part in (start, end):
                hh, mm = part.split(':')
                assert 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59
        except Exception as exc:
            raise ValueError('hours must look like 09:30-18:30') from exc
        return v

class SendWindows(_Strict):
    email: Window = Window()
    forms_and_ats: Union[Literal['always'], Window] = 'always'

class PerMethodCaps(_Strict):
    email: int = Field(15, ge=0)
    google_form: int = Field(30, ge=0)
    ats: int = Field(30, ge=0)

class Addresses(_Strict):
    send_from: str
    daily_summary_to: str

class TestMode(_Strict):
    __test__ = False
    enabled: bool = True
    email_recipient: str
    sample_form_url: Optional[str] = None

class GmailAccount(_Strict):
    name: str
    address: str
    credentials_file: str

class Gmail(_Strict):
    accounts: List[GmailAccount] = Field(..., min_length=1)
    imap_host: str = 'imap.gmail.com'
    smtp_host: str = 'smtp.gmail.com'
    processed_label: str = 'JobBot/processed'
    forward_tag: str = 'JobPost'
    lookback_days: int = Field(14, ge=1, le=365)
    max_messages_per_scan: int = Field(300, ge=1, le=5000)
    alert_senders: Dict[str, List[str]] = {}

    def site_for_sender(self, sender: str) -> Optional[str]:
        sender = (sender or '').strip().lower()
        if '@' not in sender:
            return None
        domain = sender.split('@', 1)[1]
        for site, entries in self.alert_senders.items():
            for e in entries:
                e = e.strip().lower()
                if '@' in e:
                    if sender == e:
                        return site
                elif domain == e or domain.endswith('.' + e):
                    return site
        return None

    def all_sender_terms(self) -> List[str]:
        return [e for entries in self.alert_senders.values() for e in entries]

    @property
    def primary(self) -> GmailAccount:
        return self.accounts[0]

class Paths(_Strict):
    database: str = 'data/app.db'
    cvs_dir: str = 'data/cvs'
    profile_dir: str = 'profile'
    person: str = 'person.yaml'
    profile_md: str = 'PROFILE.md'
    coach_notes: str = 'COACH_NOTES.md'
    fit_rules: str = 'fit_rules.yaml'
    email_rules: str = 'email_rules.yaml'
    form_rules: str = 'form_rules.yaml'
    master_cv: str = 'master_cv.md'
    cv_versions: str = 'cv_versions.json'
    placements_xlsx: str = ''
    companies_seed: str = 'companies_seed.yaml'

class LLM(_Strict):
    provider: str = 'anthropic'
    extract_model: Optional[str] = None
    write_model: Optional[str] = None
    vision_model: Optional[str] = None
    max_tokens: Optional[int] = None
    secrets_file: str = 'secrets/.env'
    daily_budget_usd: float = Field(2.0, ge=0)
    timeout_seconds: int = Field(120, ge=10)

class FormsAI(_Strict):
    enabled: bool = True
    model: str = 'claude-sonnet-5-5'
    written_answers: Literal['review', 'auto'] = 'review'

class AIFeatures(_Strict):
    scoring: bool = True
    cv_choice: bool = True
    inbox_posts: bool = True
    alert_emails: bool = True
    emails: bool = True
    consent: bool = True
    find_feeds: bool = True
    web_posts: bool = False
    cv_tuning: bool = True
    default_route: str = Field('api', pattern='^(api|plan|chatgpt|gemini)$')
    plan_daily_calls: int = Field(0, ge=0, le=5000)
    catch_up: bool = False
    plan_catchup_minutes: int = Field(60, ge=10)
    fast_model: str = 'claude-haiku-5-5'
    write_model: str = 'claude-sonnet-5-5'
    feed_search_budget_usd: float = Field(12.0, ge=0)
    feed_search_batch: int = Field(5, ge=1, le=10)
    scoring_batch: int = Field(20, ge=1, le=50)
    scoring_max_per_run: int = Field(200, ge=0, le=2000)

class Search(_Strict):
    provider: Literal['none', 'claude', 'brave'] = 'none'
    daily_at: str = '11:00'
    max_queries: int = Field(12, ge=1, le=60)
    max_age_days: int = Field(7, ge=1, le=30)
    max_results_per_query: int = Field(10, ge=1, le=20)
    phrases: List[str] = ['send your CV to', 'share your resume at', 'email your CV to']
    keywords: List[str] = ['Key Account Manager', 'Business Development', 'Relationship Manager', 'Sales Manager', 'Marketing Executive', 'Brand Manager', 'Strategy Associate', 'Business Analyst', 'Management Trainee', 'Customer Success']
    cities: List[str] = ['Bengaluru', 'Mumbai', 'Delhi', 'Hyderabad', 'Pune', 'Chennai', 'Gurugram', 'Noida']
    secrets_file: str = 'secrets/brave.env'

    @field_validator('daily_at')
    @classmethod
    def _daily_at(cls, v: str) -> str:
        if not re.fullmatch('\\d{2}:\\d{2}', v):
            raise ValueError('search.daily_at must look like 11:00')
        return v

class LinkedInAuto(_Strict):
    auto: bool = False
    times: List[str] = ['09:30', '13:30', '18:30']
    searches_per_run: int = Field(3, ge=1, le=12)
    posted: Literal['past-24h', 'past-week'] = 'past-24h'
    scrolls: int = Field(8, ge=0, le=30)
    scroll_pause_ms: int = Field(2000, ge=500, le=10000)
    between_searches_seconds: int = Field(45, ge=5, le=600)

class Alerts(_Strict):
    kinds: List[str] = ['interview', 'assessment']
    ntfy_server: str = 'https://ntfy.sh'
    topic_file: str = 'secrets/ntfy_topic.txt'
    email_fallback: bool = False
    reply_draft: bool = True
    availability: str = "I'm flexible and can make myself available at a time that suits you."

class Schedule(_Strict):
    enabled: bool = True
    gmail_scan_every_hours: int = Field(2, ge=1, le=24)
    active_hours: str = '08:00-22:00'
    retry_after_minutes: int = Field(10, ge=1, le=120)
    retries: int = Field(2, ge=0, le=5)
    summary_time: str = '20:30'

    @field_validator('summary_time')
    @classmethod
    def _summary_time(cls, v: str) -> str:
        if not re.fullmatch('\\d{2}:\\d{2}', v):
            raise ValueError('summary_time must look like 20:30')
        return v

    @field_validator('active_hours')
    @classmethod
    def _hours(cls, v: str) -> str:
        if not re.fullmatch('\\d{2}:\\d{2}-\\d{2}:\\d{2}', v):
            raise ValueError('active_hours must look like 08:00-22:00')
        return v

class FollowUp(_Strict):
    enabled: bool = True
    after_days: int = Field(7, ge=1, le=60)

class ManualList(_Strict):
    platforms: List[str] = ['linkedin', 'naukri', 'iimjobs']
    per_day: int = Field(20, ge=1, le=100)
    more: int = Field(10, ge=1, le=50)
    max_per_company: int = Field(2, ge=1)
    max_family_share: float = Field(0.4, gt=0, le=1)

class Browser(_Strict):
    profile_dir: str = 'data/browser-profile'
    channel: Optional[str] = 'chrome'
    headless: bool = False
    keep_open_minutes: int = Field(30, ge=1, le=240)
    batch_open_minutes: int = Field(120, ge=5, le=480)
    page_timeout_seconds: int = Field(40, ge=5, le=300)
    max_pages: int = Field(12, ge=1, le=50)
    auto_open: bool = True
    auto_open_times: List[str] = ['10:30', '17:30']
    auto_open_count: int = Field(10, ge=0, le=50)
    auto_open_window_hours: int = Field(3, ge=1, le=12)

class Careers(_Strict):
    enabled: bool = True
    check_times: List[str] = ['10:00', '17:00']
    per_host_seconds: float = Field(2.0, ge=0.5, le=60)
    cache_hours: float = Field(6, ge=0, le=72)
    detect_per_run: int = Field(60, ge=0, le=1000)
    redetect_days: int = Field(30, ge=1, le=365)
    max_details_per_company: int = Field(30, ge=1, le=200)
    keep_locations_abroad: List[str] = ['dubai|abu dhabi|\\buae\\b|united arab emirates']
    workday_searches: List[str] = ['sales', 'business development', 'account', 'marketing', 'strategy', 'customer success', 'partnerships', 'management trainee']

    @field_validator('check_times')
    @classmethod
    def _times(cls, v: List[str]) -> List[str]:
        for t in v:
            dt.time.fromisoformat(t)
        return v

class Server(_Strict):
    host: str = '127.0.0.1'
    port: int = 8000
    public_url: Optional[str] = None

class Config(_Strict):
    mode: Literal['trial', 'auto'] = 'trial'
    fit_threshold: int = Field(60, ge=0, le=100)
    review_threshold: int = Field(45, ge=0, le=100)
    daily_cap: int = Field(15, ge=0)
    daily_cap_after_first_week: int = Field(30, ge=0)
    max_per_company_per_week: int = Field(2, ge=0)
    career_sites_submit: Literal['auto', 'you'] = 'auto'
    auto_send_email: bool = False
    per_method_caps: PerMethodCaps = PerMethodCaps()
    send_window: SendWindows = SendWindows()
    require_verified_answers: bool = True
    one_per_company_role: bool = True
    max_job_age_days: int = Field(30, ge=1)
    timezone: str = 'Asia/Kolkata'
    addresses: Addresses
    test_mode: TestMode
    cv_file_name: Optional[str] = None
    gmail: Optional[Gmail] = None
    paths: Paths = Paths()
    llm: LLM = LLM()
    forms_ai: FormsAI = FormsAI()
    ai: AIFeatures = AIFeatures()
    search: Search = Search()
    linkedin: LinkedInAuto = LinkedInAuto()
    alerts: Alerts = Alerts()
    server: Server = Server()
    schedule: Schedule = Schedule()
    manual_list: ManualList = ManualList()
    follow_up: FollowUp = FollowUp()
    browser: Browser = Browser()
    careers: Careers = Careers()
    _root: Path = PrivateAttr(default=PROJECT_ROOT)
    _source: Optional[Path] = PrivateAttr(default=None)

    @model_validator(mode='after')
    def _check(self) -> 'Config':
        if self.review_threshold > self.fit_threshold:
            raise ValueError('review_threshold must not be higher than fit_threshold')
        if self.test_mode.enabled and (not self.test_mode.email_recipient):
            raise ValueError('test_mode.email_recipient is required while test mode is on')
        return self

    @property
    def root(self) -> Path:
        return self._root

    @property
    def source(self) -> Optional[Path]:
        return self._source

    def resolve(self, rel: str) -> Path:
        p = Path(rel).expanduser()
        return p if p.is_absolute() else self._root / p

    @property
    def db_path(self) -> Path:
        return self.resolve(self.paths.database)

    @property
    def cvs_dir(self) -> Path:
        return self.resolve(self.paths.cvs_dir)

    @property
    def profile_dir(self) -> Path:
        return self.resolve(self.paths.profile_dir)

    def in_profile(self, rel: str) -> Path:
        p = Path(rel).expanduser()
        return p if p.is_absolute() else self.profile_dir / p

    @property
    def person_file(self) -> Path:
        return self.in_profile(self.paths.person)

    @property
    def profile_md(self) -> Path:
        return self.in_profile(self.paths.profile_md)

    @property
    def coach_notes(self) -> Path:
        return self.in_profile(self.paths.coach_notes)

    @property
    def fit_rules(self) -> Path:
        return self.in_profile(self.paths.fit_rules)

    @property
    def email_rules(self) -> Path:
        return self.in_profile(self.paths.email_rules)

    @property
    def form_rules(self) -> Path:
        return self.in_profile(self.paths.form_rules)

    @property
    def master_cv(self) -> Path:
        return self.in_profile(self.paths.master_cv)

    @property
    def cv_versions(self) -> Path:
        return self.in_profile(self.paths.cv_versions)

    @property
    def placements_xlsx(self) -> Optional[Path]:
        return self.in_profile(self.paths.placements_xlsx) if self.paths.placements_xlsx else None

    @property
    def person(self):
        from .person import load
        return load(self.person_file)

    @property
    def gmail_credentials(self) -> Optional[Path]:
        return self.resolve(self.gmail.primary.credentials_file) if self.gmail else None

    def account_credentials(self, account: 'GmailAccount') -> Path:
        return self.resolve(account.credentials_file)

def config_path(path: Optional[Union[str, Path]]=None) -> Path:
    if path:
        return Path(path).expanduser().resolve()
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser().resolve()
    return PROJECT_ROOT / 'config.yaml'

def load_config(path: Optional[Union[str, Path]]=None) -> Config:
    p = config_path(path)
    data = yaml.safe_load(p.read_text(encoding='utf-8')) or {}
    cfg = Config(**data)
    cfg._root = p.parent
    cfg._source = p
    if not cfg.cv_file_name:
        try:
            cfg.cv_file_name = cfg.person.cv_file_name
        except Exception:
            cfg.cv_file_name = 'CV.pdf'
    return cfg
