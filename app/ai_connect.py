from __future__ import annotations
import json
import re
import shlex
import sqlite3
from typing import Dict, Optional, Tuple
from .config import Config
from .db import utcnow
KEY = 'ai.connection'
SERVICE_KEY_FILE = 'secrets/ai.env'
SERVICE_KEY_NAME = 'AI_API_KEY'
WEB_KINDS = ('plan', 'api')
KINDS: Dict[str, Dict[str, str]] = {'plan': {'label': 'Claude — my Claude subscription', 'short': 'Claude subscription', 'note': 'Pro or Max. Needs Claude Code on this computer, signed in once.', 'install': 'Install Claude Code: in Terminal run `curl -fsSL https://claude.ai/install.sh | bash`, then run `claude` once and sign in with your Claude account.'}, 'chatgpt': {'label': 'ChatGPT — my ChatGPT subscription', 'short': 'ChatGPT subscription', 'note': "Plus, Pro or Business. Needs OpenAI's Codex on this computer, signed in once.", 'install': ''}, 'gemini': {'label': 'Gemini — my Google account', 'short': 'Gemini (Google account)', 'note': "Free, or Google AI Pro. Needs Google's Gemini CLI on this computer, signed in once.", 'install': ''}, 'copilot': {'label': 'GitHub Copilot — my Copilot subscription', 'short': 'GitHub Copilot', 'note': "Needs GitHub's Copilot CLI on this computer, signed in once.", 'install': ''}, 'api': {'label': 'Claude — a Claude API key', 'short': 'Claude API key', 'note': 'Pay per use, from console.anthropic.com.', 'install': ''}, 'service': {'label': 'Any other AI service — its web address and API key', 'short': 'AI service', 'note': 'OpenAI, Gemini, OpenRouter, Groq, Mistral, DeepSeek, Grok, Azure, or a free AI on this computer (Ollama, LM Studio).', 'install': ''}, 'command': {'label': 'Any AI program on this computer', 'short': 'AI program', 'note': 'A command that reads the request on its input and prints the answer.', 'install': ''}}
ORDER = ('plan', 'chatgpt', 'gemini', 'copilot', 'api', 'service', 'command')
SERVICES: Dict[str, Tuple[str, str, bool]] = {'openai': ("OpenAI (ChatGPT's API)", 'https://api.openai.com/v1', True), 'google': ('Google Gemini API', 'https://generativelanguage.googleapis.com/v1beta/openai', True), 'openrouter': ('OpenRouter (many AIs, one key)', 'https://openrouter.ai/api/v1', True), 'groq': ('Groq', 'https://api.groq.com/openai/v1', True), 'mistral': ('Mistral', 'https://api.mistral.ai/v1', True), 'deepseek': ('DeepSeek', 'https://api.deepseek.com/v1', True), 'xai': ('xAI (Grok)', 'https://api.x.ai/v1', True), 'perplexity': ('Perplexity', 'https://api.perplexity.ai', True), 'azure': ("Azure OpenAI (your company's)", '', True), 'ollama': ('Ollama on this computer (free)', 'http://localhost:11434/v1', False), 'lmstudio': ('LM Studio on this computer (free)', 'http://localhost:1234/v1', False), 'other': ('Another service', '', True)}

def _install_notes() -> None:
    from .other_ai import PROVIDERS
    for k in ('chatgpt', 'gemini', 'copilot'):
        KINDS[k]['install'] = PROVIDERS[k]['install']
_install_notes()

def connection(conn: Optional[sqlite3.Connection], cfg: Config) -> Dict:
    if conn is not None:
        try:
            row = conn.execute('SELECT value FROM settings WHERE key = ?', (KEY,)).fetchone()
            if row and row[0]:
                c = json.loads(row[0])
                if c.get('kind') in KINDS:
                    return c
            legacy = [r[0] for r in conn.execute("SELECT value FROM settings WHERE key LIKE 'ai.%' AND key != ?", (KEY,))]
            for v in ('plan', 'chatgpt', 'gemini', 'api'):
                if v in legacy:
                    return {'kind': v}
        except (sqlite3.Error, ValueError):
            pass
    return {'kind': cfg.ai.default_route if cfg.ai.default_route in KINDS else 'api'}

def kind(conn: Optional[sqlite3.Connection], cfg: Config) -> str:
    return connection(conn, cfg)['kind']

def save(conn: sqlite3.Connection, data: Dict) -> None:
    if data.get('kind') not in KINDS:
        raise ValueError(f'unknown AI connection {data.get('kind')!r}')
    clean = {k: v for k, v in data.items() if k in ('kind', 'service', 'base_url', 'model', 'command') and v}
    with conn:
        conn.execute('INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at', (KEY, json.dumps(clean), utcnow()))

def label(c: Dict) -> str:
    k = c.get('kind')
    if k == 'service':
        name = SERVICES.get(c.get('service') or 'other', SERVICES['other'])[0]
        return f'{name}, model {c.get('model') or '?'}'
    if k == 'command':
        return f'AI program: {c.get('command') or '?'}'
    return KINDS.get(k, {}).get('short', k or '?')

def service_key(cfg: Config) -> Optional[str]:
    p = cfg.resolve(SERVICE_KEY_FILE)
    try:
        for line in p.read_text(encoding='utf-8').splitlines():
            if line.startswith(SERVICE_KEY_NAME + '='):
                v = line.split('=', 1)[1].strip()
                return v or None
    except OSError:
        return None
    return None

def save_service_key(cfg: Config, key: str) -> None:
    import os
    p = cfg.resolve(SERVICE_KEY_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'{SERVICE_KEY_NAME}={key}\n', encoding='utf-8')
    os.chmod(p, 384)

def problem(conn: Optional[sqlite3.Connection], cfg: Config, c: Optional[Dict]=None) -> Optional[str]:
    c = c or connection(conn, cfg)
    k = c['kind']
    if k == 'plan':
        from . import claude_plan
        return None if claude_plan.available(cfg) else KINDS['plan']['install']
    if k == 'api':
        from . import llm
        return None if llm.available(cfg) else f'No Claude API key in {cfg.llm.secrets_file}.'
    if k in ('chatgpt', 'gemini', 'copilot'):
        from . import other_ai
        return None if other_ai.available(cfg, k) else KINDS[k]['install']
    if k == 'service':
        if not c.get('base_url') or not c.get('model'):
            return "The AI service needs its web address and the model's name."
        needs_key = SERVICES.get(c.get('service') or 'other', SERVICES['other'])[2]
        if needs_key and (not service_key(cfg)):
            return "The AI service's API key isn't saved yet."
        return None
    if k == 'command':
        cmd = c.get('command') or ''
        if not cmd.strip():
            return 'Type the command that runs your AI program.'
        import shutil
        try:
            prog = shlex.split(cmd)[0]
        except ValueError:
            return "That command can't be read (check the quotes)."
        return None if shutil.which(prog) or __import__('os').path.isfile(prog) else f"“{prog}” isn't on this computer."
    return 'Unknown AI connection.'

def ready(conn: Optional[sqlite3.Connection], cfg: Config) -> bool:
    return problem(conn, cfg) is None

def from_form(conn: sqlite3.Connection, cfg: Config, form) -> Tuple[bool, str]:
    from . import llm
    k = str(form.get('kind') or '')
    if k not in KINDS:
        return (False, 'Choose which AI Jarbis should use.')
    data: Dict = {'kind': k}
    if k == 'api':
        key = re.sub('\\s+', '', str(form.get('api_key') or ''))
        if key:
            if not key.startswith('sk-ant-'):
                return (False, "That doesn't look like a Claude API key (they start with sk-ant-).")
            if not llm.available(cfg):
                p = cfg.resolve(cfg.llm.secrets_file)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f'{llm.KEY_NAME}={key}\n', encoding='utf-8')
                __import__('os').chmod(p, 384)
    elif k == 'service':
        svc = str(form.get('service') or 'other')
        if svc not in SERVICES:
            svc = 'other'
        base = str(form.get('base_url') or '').strip().rstrip('/') or SERVICES[svc][1]
        if not re.match('^https?://[^\\s]+$', base):
            return (False, "The service's web address should start with https:// (or http://localhost for one on this computer).")
        if base.startswith('http://') and (not re.match('^http://(localhost|127\\.0\\.0\\.1)(:\\d+)?(/|$)', base)):
            return (False, 'Only an AI on this computer may use http://; online services need https://.')
        data.update(service=svc, base_url=base, model=str(form.get('model') or '').strip())
        key = re.sub('\\s+', '', str(form.get('service_key') or ''))
        if key:
            save_service_key(cfg, key)
    elif k == 'command':
        data['command'] = str(form.get('command') or '').strip()
    why = problem(conn, cfg, data)
    if why:
        save(conn, data)
        return (False, why)
    save(conn, data)
    return (True, f'Your AI is now: {label(data)}.')
TEST_TOOL = {'name': 'check', 'description': "Say you're working.", 'input_schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']}}

def test(conn: sqlite3.Connection, cfg: Config) -> Tuple[bool, str]:
    from . import ai_assist as AIA, llm
    try:
        got = AIA.ask(conn, cfg, purpose='ai_test', model=cfg.ai.fast_model, system=[{'type': 'text', 'text': 'Answer the check with ok = true.'}], user='Are you working?', tool=TEST_TOOL, max_tokens=200)
    except llm.LLMError as exc:
        return (False, f"Your AI didn't answer: {str(exc)[:200]}")
    return (bool(got.get('ok', True)), f'Your AI is working ({label(connection(conn, cfg))}).')

def view(conn: Optional[sqlite3.Connection], cfg: Config) -> Dict:
    from . import claude_plan, llm, other_ai
    c = connection(conn, cfg)
    found = {'plan': claude_plan.available(cfg), 'api': llm.available(cfg), **{k: other_ai.available(cfg, k) for k in ('chatgpt', 'gemini', 'copilot')}, 'service': bool(service_key(cfg)) or c.get('service') in ('ollama', 'lmstudio'), 'command': False}
    return {'current': c, 'label': label(c), 'problem': problem(conn, cfg, c), 'web': c['kind'] in WEB_KINDS, 'kinds': [(k, KINDS[k], found[k]) for k in ORDER], 'services': SERVICES, 'has_api_key': found['api'], 'has_service_key': bool(service_key(cfg))}
