from __future__ import annotations
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional
import httpx
from .config import Config
from .db import utcnow
API_URL = 'https://api.anthropic.com/v1/messages'
API_VERSION = '2023-06-01'
KEY_NAME = 'ANTHROPIC_API_KEY'
PRICES = {'claude-sonnet-5-5': (2.0, 10.0, 0.1, 2.5), 'claude-haiku-5-5': (0.1, 0.5, 0.01, 0.125), 'claude-opus-5-5': (4.0, 20.0, 0.2, 5.0)}

class LLMError(Exception):
    pass

class LLMUnavailable(LLMError):
    pass

def api_key(cfg: Config) -> Optional[str]:
    if os.environ.get(KEY_NAME):
        return os.environ[KEY_NAME].strip()
    path = cfg.resolve(cfg.llm.secrets_file)
    if not Path(path).is_file():
        return None
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line.startswith(KEY_NAME) and '=' in line:
            v = line.split('=', 1)[1].strip().strip('"').strip("'")
            return v or None
    return None

def available(cfg: Config) -> bool:
    return bool(api_key(cfg)) and cfg.llm.daily_budget_usd > 0
WEB_SEARCH_USD = 0.01

def cost(model: str, usage: Dict) -> Optional[float]:
    p = PRICES.get(model)
    if not p:
        return None
    searches = (usage.get('server_tool_use') or {}).get('web_search_requests') or 0
    return round((usage.get('input_tokens', 0) * p[0] + usage.get('output_tokens', 0) * p[1] + usage.get('cache_read_input_tokens', 0) * p[2] + usage.get('cache_creation_input_tokens', 0) * p[3]) / 1000000.0 + searches * WEB_SEARCH_USD, 6)
ONE_OFF = ('find_feeds', 'web_posts')

def spent_today(conn: sqlite3.Connection, cfg: Config, now: Optional[dt.datetime]=None, purposes: Optional[tuple]=None, exclude: tuple=ONE_OFF) -> float:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg.timezone)
    except Exception:
        tz = dt.timezone.utc
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    q, args = ('SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE ts >= ?', [start.isoformat(timespec='seconds')])
    if purposes:
        q += ' AND purpose IN (%s)' % ','.join('?' * len(purposes))
        args += list(purposes)
    elif exclude:
        q += ' AND purpose NOT IN (%s)' % ','.join('?' * len(exclude))
        args += list(exclude)
    return conn.execute(q, args).fetchone()[0]

def _log(conn, purpose, model, usage, ok=True, error=None) -> None:
    with conn:
        conn.execute('INSERT INTO llm_calls (ts, purpose, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, ok, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (utcnow(), purpose, model, usage.get('input_tokens', 0), usage.get('output_tokens', 0), usage.get('cache_read_input_tokens', 0), usage.get('cache_creation_input_tokens', 0), cost(model, usage) if ok else None, 1 if ok else 0, (error or '')[:300] or None))

def call(conn: sqlite3.Connection, cfg: Config, *, purpose: str, model: str, system: List[Dict], messages: List[Dict], max_tokens: int=4000, tools: Optional[List[Dict]]=None, tool_choice: Optional[Dict]=None, transport: Optional[httpx.BaseTransport]=None, extra_budget_usd: float=0.0) -> Dict:
    try:
        from .ai_assist import route_for_purpose
        how = route_for_purpose(conn, cfg, purpose)
    except Exception:
        how = 'api'
    if how == 'off':
        raise LLMUnavailable('The AI is switched off for this (Settings → Your AI).')
    if how == 'plan':
        from . import claude_plan
        return claude_plan.call(conn, cfg, purpose=purpose, model=model, system=system, messages=messages, tools=tools)
    if how in ('chatgpt', 'gemini', 'copilot', 'command'):
        from . import other_ai
        return other_ai.call(conn, cfg, how, purpose=purpose, model=model, system=system, messages=messages, tools=tools)
    if how == 'service':
        from . import other_ai
        return other_ai.call_service(conn, cfg, purpose=purpose, model=model, system=system, messages=messages, tools=tools, max_tokens=max_tokens)
    key = api_key(cfg)
    if not key:
        raise LLMUnavailable(f'No {KEY_NAME} in {cfg.llm.secrets_file}.')
    if purpose in ONE_OFF:
        budget, spent = (max(0.0, extra_budget_usd), spent_today(conn, cfg, purposes=(purpose,)))
    else:
        budget, spent = (cfg.llm.daily_budget_usd, spent_today(conn, cfg))
    if budget <= 0 or spent >= budget:
        raise LLMUnavailable(f"Today's Claude budget (${budget:.2f}) is used up.")
    body: Dict = {'model': model, 'max_tokens': max_tokens, 'system': system, 'messages': messages}
    if tools:
        body['tools'] = tools
    if tool_choice:
        body['tool_choice'] = tool_choice
    headers = {'x-api-key': key, 'anthropic-version': API_VERSION, 'content-type': 'application/json'}
    try:
        with httpx.Client(timeout=cfg.llm.timeout_seconds, transport=transport) as client:
            r = client.post(API_URL, headers=headers, content=json.dumps(body))
    except httpx.HTTPError as exc:
        _log(conn, purpose, model, {}, ok=False, error=f'{type(exc).__name__}: {exc}')
        raise LLMError(f"Couldn't reach Claude: {type(exc).__name__}") from exc
    if r.status_code != 200:
        try:
            msg = r.json().get('error', {}).get('message', '')
        except ValueError:
            msg = r.text[:200]
        _log(conn, purpose, model, {}, ok=False, error=f'HTTP {r.status_code}: {msg}')
        if r.status_code in (401, 403):
            raise LLMUnavailable(f'Claude refused the API key (HTTP {r.status_code}). Check {cfg.llm.secrets_file}.')
        raise LLMError(f'Claude answered HTTP {r.status_code}: {msg[:160]}')
    data = r.json()
    _log(conn, purpose, model, data.get('usage') or {})
    return data

def tool_input(data: Dict, name: str) -> Dict:
    for block in data.get('content') or []:
        if block.get('type') == 'tool_use' and block.get('name') == name:
            return block.get('input') or {}
    raise LLMError("Claude didn't return the answers in the expected format.")
