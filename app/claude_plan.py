from __future__ import annotations
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional
from .config import Config
from .db import utcnow
from .llm import LLMError, LLMUnavailable
MODEL_PREFIX = 'claude-code:'
RUN = subprocess.run
PLACES = ['~/.local/bin/claude', '~/.claude/local/claude', '/opt/homebrew/bin/claude', '/usr/local/bin/claude', '~/.npm-global/bin/claude', '~/.local/bin/claude.exe', '~/AppData/Roaming/npm/claude.cmd', '~/AppData/Local/Programs/claude/claude.exe']
SIGN_IN = "Claude Code isn't signed in to your Claude account: open Terminal, run `claude`, sign in, then type /exit."

def find_cli() -> Optional[str]:
    found = shutil.which('claude')
    if found:
        return found
    for p in PLACES:
        q = Path(os.path.expanduser(p))
        if q.exists() and os.access(q, os.X_OK):
            return str(q)
    return None

def available(cfg: Config) -> bool:
    return find_cli() is not None

def version() -> Optional[str]:
    cli = find_cli()
    if not cli:
        return None
    try:
        r = RUN([cli, '--version'], capture_output=True, text=True, timeout=20)
        return (r.stdout or r.stderr or '').strip().splitlines()[0][:60] if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None

def calls_today(conn: sqlite3.Connection, cfg: Config) -> int:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg.timezone)
    except Exception:
        tz = dt.timezone.utc
    start = dt.datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    return conn.execute('SELECT COUNT(*) FROM llm_calls WHERE ts >= ? AND model LIKE ?', (start.isoformat(timespec='seconds'), MODEL_PREFIX + '%')).fetchone()[0]
PAUSE_KEY = 'ai.plan_paused_until'
LIMIT_RX = re.compile('usage limit|rate limit|limit reached|hit your (usage )?limit|out of (usage|credits)|too many requests', re.I)
DEFAULT_REST = dt.timedelta(minutes=30)

def _tz(cfg: Config):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.timezone)
    except Exception:
        return dt.timezone.utc

def reset_time(text: str, cfg: Config, now: Optional[dt.datetime]=None) -> dt.datetime:
    now = now or dt.datetime.now(dt.timezone.utc)
    text = text or ''
    m = re.search('\\|\\s*(\\d{10})\\b', text)
    if m:
        at = dt.datetime.fromtimestamp(int(m.group(1)), dt.timezone.utc)
        if now < at < now + dt.timedelta(days=8):
            return at
    m = re.search('resets?\\s+(?:at\\s+)?(?:[A-Za-z]{3,9}\\.?\\s+\\d{1,2},?\\s+)?(\\d{1,2})(?::(\\d{2}))?\\s*([ap]\\.?m\\.?)?', text, re.I)
    if m:
        hour, minute, ampm = (int(m.group(1)), int(m.group(2) or 0), (m.group(3) or '').lower().replace('.', ''))
        if ampm == 'pm' and hour < 12:
            hour += 12
        if ampm == 'am' and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            tz = _tz(cfg)
            z = re.search('\\(([A-Za-z_]+/[A-Za-z_]+)\\)', text)
            if z:
                try:
                    from zoneinfo import ZoneInfo
                    tz = ZoneInfo(z.group(1))
                except Exception:
                    pass
            local = now.astimezone(tz)
            at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at <= local:
                at += dt.timedelta(days=1)
            return at.astimezone(dt.timezone.utc)
    return now + DEFAULT_REST

def paused_until(conn: sqlite3.Connection, now: Optional[dt.datetime]=None) -> Optional[dt.datetime]:
    try:
        row = conn.execute('SELECT value FROM settings WHERE key = ?', (PAUSE_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        at = dt.datetime.fromisoformat(row[0])
    except ValueError:
        return None
    return at if at > (now or dt.datetime.now(dt.timezone.utc)) else None

def _pause(conn: sqlite3.Connection, cfg: Config, text: str) -> dt.datetime:
    at = reset_time(text, cfg)
    with conn:
        conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (PAUSE_KEY, at.isoformat(timespec='seconds'), utcnow()))
    return at

def _unpause(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute('DELETE FROM settings WHERE key = ?', (PAUSE_KEY,))

def resting_text(at: dt.datetime, cfg: Config) -> str:
    t = at.astimezone(_tz(cfg))
    return f'{t.hour % 12 or 12}:{t:%M %p}'.lower()

def calls_since(conn: sqlite3.Connection, days: int) -> int:
    start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec='seconds')
    return conn.execute('SELECT COUNT(*) FROM llm_calls WHERE ts >= ? AND model LIKE ?', (start, MODEL_PREFIX + '%')).fetchone()[0]

def alias(model: str) -> str:
    m = (model or '').lower()
    for a in ('haiku', 'sonnet', 'opus', 'fable'):
        if a in m:
            return a
    return 'sonnet'

def _text(content) -> str:
    if isinstance(content, str):
        return content
    return '\n\n'.join((b.get('text', '') for b in content or [] if isinstance(b, dict) and b.get('type') == 'text'))

def _log(conn, purpose, model, usage, ok=True, error=None) -> None:
    with conn:
        conn.execute('INSERT INTO llm_calls (ts, purpose, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, ok, error) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)', (utcnow(), purpose, model, usage.get('input_tokens', 0), usage.get('output_tokens', 0), usage.get('cache_read_input_tokens', 0), usage.get('cache_creation_input_tokens', 0), 1 if ok else 0, (error or '')[:500] or None))

def _json_in(text: str) -> Optional[Dict]:
    text = re.sub('^```(?:json)?\\s*|\\s*```$', '', (text or '').strip())
    m = re.search('\\{.*\\}', text, re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except ValueError:
        return None
    return v if isinstance(v, dict) else None

def call(conn: sqlite3.Connection, cfg: Config, *, purpose: str, model: str, system, messages: List[Dict], tools: Optional[List[Dict]]=None, timeout: Optional[int]=None) -> Dict:
    cli = find_cli()
    if not cli:
        raise LLMUnavailable("Claude Code isn't installed on this Mac (Settings → Claude explains how).")
    cap = cfg.ai.plan_daily_calls
    if cap and calls_today(conn, cfg) >= cap:
        raise LLMUnavailable(f"Today's limit of {cap} calls on your Claude plan is reached (Settings → Claude).")
    rest = paused_until(conn)
    if rest:
        raise LLMUnavailable(f"Your Claude plan's usage window is full; Jarbis carries on at {resting_text(rest, cfg)}.")
    tool = next((t for t in tools or [] if not t.get('type')), None)
    web = any((str(t.get('type', '')).startswith('web_search') for t in tools or []))
    sys_text = _text(system) if not isinstance(system, str) else system
    prompt = '\n\n'.join((_text(m.get('content')) for m in messages if m.get('role') == 'user'))
    if tool:
        prompt += f'\n\nGive your answer as the structured output: the fields of `{tool['name']}` ({tool.get('description', '')}).'
    with tempfile.TemporaryDirectory(prefix='ja-claude-') as tmp:
        sp = Path(tmp) / 'system.txt'
        sp.write_text(sys_text or 'You help with a job application tool.', encoding='utf-8')
        cmd = [cli, '-p', '--output-format', 'json', '--model', alias(model), '--system-prompt-file', str(sp), '--no-session-persistence', '--strict-mcp-config', '--tools', 'WebSearch' if web else '']
        if web:
            cmd += ['--allowedTools', 'WebSearch']
        if tool:
            cmd += ['--json-schema', json.dumps(tool['input_schema'])]
        env = {k: v for k, v in os.environ.items() if k not in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX')}
        env['PATH'] = os.pathsep.join([os.path.expanduser('~/.local/bin'), env.get('PATH', '')])
        mname = MODEL_PREFIX + alias(model)
        try:
            r = RUN(cmd, input=prompt, capture_output=True, text=True, cwd=tmp, env=env, timeout=timeout or (900 if web else 300))
        except subprocess.TimeoutExpired:
            _log(conn, purpose, mname, {}, ok=False, error='timed out')
            raise LLMError('Claude (your plan) took too long to answer.')
        except OSError as exc:
            raise LLMUnavailable(f"Couldn't start Claude Code: {exc}")
    try:
        out = json.loads(r.stdout or '')
    except ValueError:
        err = (r.stderr or r.stdout or '').strip()[-400:]
        _log(conn, purpose, mname, {}, ok=False, error=err)
        if re.search('log ?in|sign ?in|authenticat|api key', err, re.I):
            raise LLMUnavailable(SIGN_IN)
        if LIMIT_RX.search(err):
            at = _pause(conn, cfg, err)
            raise LLMUnavailable(f"Your Claude plan's usage window is full; Jarbis carries on at {resting_text(at, cfg)}.")
        raise LLMError(f'Claude Code answered: {err[:200] or 'nothing'}')
    usage = out.get('usage') or {}
    result = str(out.get('result') or '')
    if out.get('is_error') or out.get('subtype') not in (None, 'success'):
        _log(conn, purpose, mname, usage, ok=False, error=result or str(out.get('subtype')))
        if re.search('log ?in|sign ?in|authenticat|invalid api key|oauth', result, re.I):
            raise LLMUnavailable(SIGN_IN)
        if LIMIT_RX.search(result):
            at = _pause(conn, cfg, result)
            raise LLMUnavailable(f"Your Claude plan's usage window is full; Jarbis carries on at {resting_text(at, cfg)}.")
        raise LLMError("Claude (your plan) couldn't answer: " + (result or str(out.get('subtype')))[:200])
    if tool:
        got = out.get('structured_output')
        if not isinstance(got, dict):
            got = _json_in(result)
        if not isinstance(got, dict):
            _log(conn, purpose, mname, usage, ok=False, error='no structured answer')
            raise LLMError("Claude (your plan) didn't return the answers in the expected format.")
        _log(conn, purpose, mname, usage)
        _unpause(conn)
        return {'content': [{'type': 'tool_use', 'name': tool['name'], 'input': got}], 'stop_reason': 'tool_use', 'usage': usage, 'via': 'plan'}
    _log(conn, purpose, mname, usage)
    _unpause(conn)
    return {'content': [{'type': 'text', 'text': result}], 'stop_reason': 'end_turn', 'usage': usage, 'via': 'plan'}
