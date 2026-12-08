from __future__ import annotations
import copy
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
from .llm import LLMError, LLMUnavailable
RUN = subprocess.run
PROVIDERS: Dict[str, Dict] = {'chatgpt': {'label': 'ChatGPT plan', 'cli': 'codex', 'model': 'codex:chatgpt', 'places': ['~/.local/bin/codex', '/opt/homebrew/bin/codex', '/usr/local/bin/codex', '~/.npm-global/bin/codex', '~/AppData/Roaming/npm/codex.cmd'], 'install': "Install OpenAI's Codex: in Terminal run `npm install -g @openai/codex` (or `brew install codex`), then run `codex login` and sign in with your ChatGPT account.", 'sign_in': "Codex isn't signed in to your ChatGPT account: open Terminal, run `codex login` and sign in."}, 'gemini': {'label': 'Gemini', 'cli': 'gemini', 'model': 'gemini-cli', 'places': ['~/.local/bin/gemini', '/opt/homebrew/bin/gemini', '/usr/local/bin/gemini', '~/.npm-global/bin/gemini', '~/AppData/Roaming/npm/gemini.cmd'], 'install': "Install Google's Gemini CLI: in Terminal run `npm install -g @google/gemini-cli` (or `brew install gemini-cli`), then run `gemini` once and choose “Sign in with Google”.", 'sign_in': "Gemini CLI isn't signed in: open Terminal, run `gemini`, choose “Sign in with Google”, then /quit."}, 'copilot': {'label': 'GitHub Copilot', 'cli': 'copilot', 'model': 'copilot-cli', 'places': ['~/.local/bin/copilot', '/opt/homebrew/bin/copilot', '/usr/local/bin/copilot', '~/.npm-global/bin/copilot', '~/AppData/Roaming/npm/copilot.cmd'], 'install': "Install GitHub's Copilot CLI: in Terminal run `npm install -g @github/copilot` (or `brew install copilot-cli`), then run `copilot` once and type /login to sign in with GitHub.", 'sign_in': "Copilot CLI isn't signed in: open Terminal, run `copilot`, type /login and sign in with GitHub."}, 'command': {'label': 'Your AI program', 'cli': '', 'model': 'ai-program', 'places': [], 'install': 'Type the command that runs your AI program (Settings → Your AI).', 'sign_in': "Your AI program says it isn't signed in: sign in to it, then test again."}}
LIMIT_RX = re.compile('usage limit|rate limit|limit reached|quota|resource.?exhausted|too many requests|\\b429\\b|hit your (usage )?limit', re.I)
AUTH_RX = re.compile('not logged in|log ?in|sign ?in|authenticat|unauthori[sz]ed|\\b401\\b|token_invalidated|credentials', re.I)

def find_cli(provider: str) -> Optional[str]:
    p = PROVIDERS[provider]
    if not p['cli']:
        return None
    found = shutil.which(p['cli'])
    if found:
        return found
    for place in p['places']:
        q = Path(os.path.expanduser(place))
        if q.exists() and os.access(q, os.X_OK):
            return str(q)
    return None

def available(cfg: Config, provider: str) -> bool:
    if provider == 'command':
        from .ai_connect import problem
        return problem(None, cfg, {'kind': 'command', 'command': _command(None, cfg)}) is None
    return find_cli(provider) is not None

def _command(conn, cfg) -> str:
    from .ai_connect import connection
    c = connection(conn, cfg)
    return c.get('command', '') if c.get('kind') == 'command' else ''

def _pause_key(provider: str) -> str:
    return f'ai.{provider}_paused_until'

def paused_until(conn: sqlite3.Connection, provider: str) -> Optional[dt.datetime]:
    try:
        row = conn.execute('SELECT value FROM settings WHERE key = ?', (_pause_key(provider),)).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    at = dt.datetime.fromisoformat(row[0])
    return at if at > dt.datetime.now(dt.timezone.utc) else None

def _set_pause(conn: sqlite3.Connection, provider: str, at: Optional[dt.datetime]) -> None:
    from .db import utcnow
    with conn:
        conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (_pause_key(provider), at.isoformat(timespec='seconds') if at else '', utcnow()))

def _resting(conn, cfg, provider: str, text: str) -> LLMUnavailable:
    from .claude_plan import reset_time, resting_text
    at = reset_time(text, cfg)
    _set_pause(conn, provider, at)
    name = PROVIDERS.get(provider, {}).get('label', 'AI service')
    return LLMUnavailable(f'Your {name} usage window is full; Jarbis carries on at {resting_text(at, cfg)}.')

def strict_schema(schema: Dict) -> Dict:
    s = copy.deepcopy(schema)

    def walk(node):
        if not isinstance(node, dict):
            return node
        if node.get('type') == 'object' and isinstance(node.get('properties'), dict):
            req = set(node.get('required') or [])
            for k, v in node['properties'].items():
                walk(v)
                if k not in req:
                    t = v.get('type')
                    if isinstance(t, str):
                        v['type'] = [t, 'null']
            node['required'] = list(node['properties'])
            node['additionalProperties'] = False
        if node.get('type') == 'array' or (isinstance(node.get('type'), list) and 'array' in node['type']):
            walk(node.get('items'))
        return node
    return walk(s)

def _drop_nulls(v):
    if isinstance(v, dict):
        return {k: _drop_nulls(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [_drop_nulls(x) for x in v if x is not None]
    return v

def _json_in(text: str) -> Optional[Dict]:
    from .claude_plan import _json_in as j
    return j(text)

def _text(content) -> str:
    from .claude_plan import _text as t
    return t(content)

def prompt_for(system, messages: List[Dict], tool: Optional[Dict]) -> str:
    sys_text = system if isinstance(system, str) else _text(system)
    user = '\n\n'.join((_text(m.get('content')) for m in messages if m.get('role') == 'user'))
    out = ['INSTRUCTIONS (follow them exactly):', sys_text or '', '', 'REQUEST:', user]
    if tool:
        out += ['', f'ANSWER: reply with ONE JSON object and nothing else: the fields of `{tool['name']}` ({tool.get('description', '')}), matching this JSON Schema:', json.dumps(tool['input_schema'], ensure_ascii=False), "Don't run any commands or open any files: everything you need is above."]
    return '\n'.join(out)

def call(conn: sqlite3.Connection, cfg: Config, provider: str, *, purpose: str, model: str, system, messages: List[Dict], tools: Optional[List[Dict]]=None, timeout: Optional[int]=None) -> Dict:
    from .claude_plan import _log
    import shlex
    p = PROVIDERS[provider]
    if provider == 'command':
        try:
            words = shlex.split(_command(conn, cfg))
        except ValueError:
            words = []
        if not words:
            raise LLMUnavailable(p['install'])
        cli = words[0]
    else:
        cli = find_cli(provider)
        if not cli:
            raise LLMUnavailable(p['install'])
    if any((str(t.get('type', '')).startswith('web_search') for t in tools or [])):
        raise LLMUnavailable(f'This needs web search, which Jarbis does with Claude, not {p['label']}.')
    rest = paused_until(conn, provider)
    if rest:
        from .claude_plan import resting_text
        raise LLMUnavailable(f'Your {p['label']} usage window is full; Jarbis carries on at {resting_text(rest, cfg)}.')
    tool = next((t for t in tools or [] if not t.get('type')), None)
    prompt = prompt_for(system, messages, tool)
    env = {k: v for k, v in os.environ.items() if k not in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'ANTHROPIC_API_KEY')}
    env['PATH'] = os.pathsep.join([os.path.expanduser('~/.local/bin'), '/opt/homebrew/bin', os.path.expanduser('~/AppData/Roaming/npm'), env.get('PATH', '')])
    with tempfile.TemporaryDirectory(prefix=f'ja-{provider}-') as tmp:
        out_file = Path(tmp) / 'answer.json'
        if provider == 'chatgpt':
            cmd = [cli, 'exec', '--skip-git-repo-check', '--ephemeral', '--sandbox', 'read-only', '--color', 'never', '-c', 'approval_policy=never', '--output-last-message', str(out_file)]
            if tool:
                sp = Path(tmp) / 'schema.json'
                sp.write_text(json.dumps(strict_schema(tool['input_schema'])), encoding='utf-8')
                cmd += ['--output-schema', str(sp)]
            cmd.append('-')
            stdin = prompt
        elif provider == 'copilot':
            cmd, stdin = ([cli, '-p', prompt, '-s', '--no-color'], None)
        elif provider == 'command':
            pf = Path(tmp) / 'request.txt'
            pf.write_text(prompt, encoding='utf-8')
            cmd = [w.replace('{prompt_file}', str(pf)) for w in words]
            stdin = None if any(('{prompt_file}' in w for w in words)) else prompt
        else:
            cmd = [cli, '-p', 'Do exactly what the text on standard input asks.', '--output-format', 'json']
            stdin = prompt
        try:
            r = RUN(cmd, input=stdin, capture_output=True, text=True, cwd=tmp, env=env, timeout=timeout or 300)
        except subprocess.TimeoutExpired:
            _log(conn, purpose, p['model'], {}, ok=False, error='timed out')
            raise LLMError(f'{p['label']} took too long to answer.')
        except OSError as exc:
            raise LLMUnavailable(f"Couldn't start {p['cli']}: {exc}")
        answer = out_file.read_text(encoding='utf-8') if out_file.is_file() else ''
    err = (r.stderr or '').strip()
    usage: Dict = {}
    if provider == 'gemini':
        try:
            out = json.loads(r.stdout or '')
        except ValueError:
            out = {}
        if out.get('error'):
            err = json.dumps(out['error'])[:400]
        answer = str(out.get('response') or '')
        stats = (out.get('stats') or {}).get('models') or {}
        for m in stats.values() if isinstance(stats, dict) else []:
            t = (m or {}).get('tokens') or {}
            usage['input_tokens'] = usage.get('input_tokens', 0) + int(t.get('prompt') or 0)
            usage['output_tokens'] = usage.get('output_tokens', 0) + int(t.get('candidates') or 0)
    elif not answer:
        answer = (r.stdout or '').strip()
    if r.returncode != 0 or not answer.strip():
        msg = (err or r.stdout or '').strip()[-400:]
        _log(conn, purpose, p['model'], usage, ok=False, error=msg or f'exit {r.returncode}')
        if LIMIT_RX.search(msg):
            raise _resting(conn, cfg, provider, msg)
        if AUTH_RX.search(msg):
            raise LLMUnavailable(p['sign_in'])
        raise LLMError(f'{p['label']} answered: {msg[:200] or 'nothing'}')
    if tool:
        got = _json_in(answer)
        if not isinstance(got, dict):
            _log(conn, purpose, p['model'], usage, ok=False, error='no structured answer')
            raise LLMError(f"{p['label']} didn't return the answers in the expected format.")
        _log(conn, purpose, p['model'], usage)
        _set_pause(conn, provider, None)
        return {'content': [{'type': 'tool_use', 'name': tool['name'], 'input': _drop_nulls(got)}], 'stop_reason': 'tool_use', 'usage': usage, 'via': provider}
    _log(conn, purpose, p['model'], usage)
    _set_pause(conn, provider, None)
    return {'content': [{'type': 'text', 'text': answer}], 'stop_reason': 'end_turn', 'usage': usage, 'via': provider}
TRANSPORT = None

def call_service(conn: sqlite3.Connection, cfg: Config, *, purpose: str, model: str, system, messages: List[Dict], tools: Optional[List[Dict]]=None, max_tokens: int=4000, timeout: Optional[int]=None) -> Dict:
    import httpx
    from .ai_connect import SERVICES, connection, problem, service_key
    from .claude_plan import _log
    c = connection(conn, cfg)
    why = problem(conn, cfg, c)
    if why:
        raise LLMUnavailable(why)
    if any((str(t.get('type', '')).startswith('web_search') for t in tools or [])):
        raise LLMUnavailable('This needs web search, which Jarbis does with Claude.')
    rest = paused_until(conn, 'service')
    if rest:
        from .claude_plan import resting_text
        raise LLMUnavailable(f"Your AI service's limit is reached; Jarbis carries on at {resting_text(rest, cfg)}.")
    tool = next((t for t in tools or [] if not t.get('type')), None)
    sys_text = system if isinstance(system, str) else _text(system)
    user = '\n\n'.join((_text(m.get('content')) for m in messages if m.get('role') == 'user'))
    if tool:
        user += '\n\nANSWER: reply with ONE JSON object and nothing else: the fields of `' + tool['name'] + '` (' + tool.get('description', '') + '), matching this JSON Schema:\n' + json.dumps(tool['input_schema'], ensure_ascii=False)
    body = {'model': c['model'], 'messages': [{'role': 'system', 'content': sys_text or 'You help with job applications.'}, {'role': 'user', 'content': user}], 'max_tokens': max_tokens}
    headers = {'Content-Type': 'application/json'}
    key = service_key(cfg)
    if key:
        headers['Authorization'] = f'Bearer {key}'
        if c.get('service') == 'azure' or 'azure.com' in c['base_url']:
            headers['api-key'] = key
    mname = f'service:{c['model']}'[:60]
    try:
        with httpx.Client(timeout=timeout or 300, transport=TRANSPORT) as h:
            r = h.post(c['base_url'].rstrip('/') + '/chat/completions', json=body, headers=headers)
    except httpx.HTTPError as exc:
        _log(conn, purpose, mname, {}, ok=False, error=str(exc)[:300])
        raise LLMError(f"Couldn't reach your AI service: {str(exc)[:150]}")
    if r.status_code != 200:
        msg = r.text[:400]
        _log(conn, purpose, mname, {}, ok=False, error=f'{r.status_code} {msg}')
        if r.status_code == 429 or LIMIT_RX.search(msg):
            raise _resting(conn, cfg, 'service', msg)
        if r.status_code in (401, 403):
            raise LLMUnavailable("Your AI service didn't accept the API key (Settings → Your AI).")
        raise LLMError(f'Your AI service answered {r.status_code}: {msg[:150]}')
    data = r.json()
    try:
        answer = data['choices'][0]['message']['content'] or ''
    except (KeyError, IndexError, TypeError):
        answer = ''
    if isinstance(answer, list):
        answer = ''.join((x.get('text', '') for x in answer if isinstance(x, dict)))
    u = data.get('usage') or {}
    usage = {'input_tokens': u.get('prompt_tokens', 0), 'output_tokens': u.get('completion_tokens', 0)}
    if tool:
        got = _json_in(answer)
        if not isinstance(got, dict):
            _log(conn, purpose, mname, usage, ok=False, error='no structured answer')
            raise LLMError("Your AI service didn't return the answers in the expected format.")
        _log(conn, purpose, mname, usage)
        _set_pause(conn, 'service', None)
        return {'content': [{'type': 'tool_use', 'name': tool['name'], 'input': _drop_nulls(got)}], 'stop_reason': 'tool_use', 'usage': usage, 'via': 'service'}
    _log(conn, purpose, mname, usage)
    _set_pause(conn, 'service', None)
    return {'content': [{'type': 'text', 'text': answer}], 'stop_reason': 'end_turn', 'usage': usage, 'via': 'service'}
