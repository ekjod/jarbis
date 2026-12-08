from __future__ import annotations
import json
import re
from typing import Dict, List, Optional, Tuple
from .answers import Field
SUBMITTY = re.compile('submit|send|apply|finish|done|confirm|register|sign ?up|create|complete|save and|post', re.I)
NEXTY = re.compile('^(next|continue|next page|next step|proceed|save (and|&) continue)$', re.I)
READ_JS = '\n() => {\n  const out = []; let n = 0;\n  const vis = el => { if (!el) return false; const r = el.getBoundingClientRect(); const s = getComputedStyle(el);\n                      return r.width > 0 && r.height > 0 && s.visibility !== \'hidden\' && s.display !== \'none\'; };\n  const txt = el => (el ? (el.innerText || el.textContent || \'\') : \'\').replace(/\\s+/g, \' \').trim();\n  const mark = el => { let id = el.getAttribute(\'data-ja\'); if (!id) { id = \'ja\' + Date.now().toString(36) + \'-\' + (n++); el.setAttribute(\'data-ja\', id); } return id; };\n  const gform = !!document.querySelector(\'form[action*="formResponse"]\') || /docs\\.google\\.com$/.test(location.host);\n  if (gform) {\n    for (const item of document.querySelectorAll(\'div[role=listitem]\')) {\n      const h = item.querySelector(\'[role=heading]\'); if (!h || !vis(item)) continue;\n      const raw = txt(h);\n      const label = raw.replace(/\\s*\\*\\s*$/, \'\');\n      const required = !!item.querySelector(\'[aria-label="Required question"], [aria-required="true"]\') || /\\*\\s*$/.test(raw);\n      const descEl = h.parentElement && h.parentElement.parentElement ? h.parentElement.parentElement.querySelector(\'[id$="-desc"], .gubaDc\') : null;\n      const hint = descEl ? txt(descEl) : \'\';\n      const groups = item.querySelectorAll(\'[role=radiogroup]\');\n      const radios = item.querySelectorAll(\'[role=radio]\');\n      const checks = item.querySelectorAll(\'[role=checkbox]\');\n      const listbox = item.querySelector(\'[role=listbox]\');\n      const base = {label, required, hint};\n      if (groups.length > 1 || item.querySelector(\'[role=grid], table\')) { out.push({...base, id: mark(item), kind: \'grid\', options: []}); continue; }\n      if (radios.length) {\n        out.push({...base, id: mark(item), kind: \'radio\', options: [...radios].map(r => ({id: mark(r), text: r.getAttribute(\'data-value\') || r.getAttribute(\'aria-label\') || txt(r)}))});\n        continue;\n      }\n      if (checks.length) {\n        out.push({...base, id: mark(item), kind: \'checkbox\', options: [...checks].map(r => ({id: mark(r), text: r.getAttribute(\'data-answer-value\') || r.getAttribute(\'aria-label\') || txt(r)}))});\n        continue;\n      }\n      if (listbox) {\n        const opts = [...listbox.querySelectorAll(\'[role=option]\')].map(o => o.getAttribute(\'data-value\')).filter(v => v && !/^choose$/i.test(v));\n        out.push({...base, id: mark(listbox), kind: \'gdropdown\', options: opts.map(t => ({id: \'\', text: t}))});\n        continue;\n      }\n      const day = item.querySelector(\'input[aria-label*="Day" i]\'), month = item.querySelector(\'input[aria-label*="Month" i]\'), year = item.querySelector(\'input[aria-label*="Year" i]\');\n      if (day && month && year) { out.push({...base, id: mark(item), kind: \'gdate\', parts: {day: mark(day), month: mark(month), year: mark(year)}, options: []}); continue; }\n      const ta = item.querySelector(\'textarea\');\n      if (ta) { out.push({...base, id: mark(ta), kind: \'textarea\', options: []}); continue; }\n      const inp = item.querySelector(\'input[type=text], input[type=email], input[type=number], input[type=tel], input[type=url], input[type=date], input[type=time], input:not([type])\');\n      if (inp) {\n        const t = (inp.getAttribute(\'type\') || \'text\').toLowerCase();\n        out.push({...base, id: mark(inp), kind: [\'date\', \'number\', \'email\', \'time\', \'tel\', \'url\'].includes(t) ? t : \'text\', options: []});\n        continue;\n      }\n      if (/add file|upload/i.test(txt(item))) { out.push({...base, id: mark(item), kind: \'gfile\', options: []}); continue; }\n      out.push({...base, id: mark(item), kind: \'unsupported\', options: []});\n    }\n  } else {\n    const labelOf = el => {\n      let t = \'\';\n      if (el.id) { const l = document.querySelector(\'label[for="\' + CSS.escape(el.id) + \'"]\'); if (l) t = txt(l); }\n      if (!t && el.getAttribute(\'aria-labelledby\')) t = el.getAttribute(\'aria-labelledby\').split(/\\s+/).map(i => txt(document.getElementById(i))).join(\' \');\n      if (!t) { const l = el.closest(\'label\'); if (l) t = txt(l); }\n      if (!t) t = el.getAttribute(\'aria-label\') || \'\';\n      if (!t) { const box = el.closest(\'.field, .form-group, .application-question, .question, li, fieldset, [class*=field], [class*=question]\');\n                if (box) { const l = box.querySelector(\'label, legend, .label, [class*=label], .text\'); if (l) t = txt(l); } }\n      if (!t) t = el.getAttribute(\'placeholder\') || el.getAttribute(\'name\') || \'\';\n      return t.trim();\n    };\n    const reqOf = (el, label) => el.required || el.getAttribute(\'aria-required\') === \'true\' || /\\*\\s*$|\\*\\s/.test(label) || /\\(required\\)/i.test(label);\n    const seen = new Set();\n    for (const el of document.querySelectorAll(\'input, textarea, select, [role=combobox]\')) {\n      if (el.closest(\'[data-ja-skip]\')) continue;\n      const tag = el.tagName.toLowerCase();\n      const t = (el.getAttribute(\'type\') || (tag === \'input\' ? \'text\' : tag)).toLowerCase();\n      if ([\'hidden\', \'submit\', \'button\', \'reset\', \'image\', \'search\'].includes(t)) continue;\n      if (t === \'file\') {\n        let label = labelOf(el) || \'\';\n        let req = false;\n        // new Greenhouse (22 Nov 2026: CVs were never attached): the input\'s own label is just "Attach"; the\n        // question ("Resume/CV*") labels the surrounding group\n        const group = el.closest(\'[role=group][aria-labelledby], fieldset, [class*=file-upload]\');\n        if (!label || /^(attach|upload|choose( a)? file|browse|select file|add file|drop files?.*)$/i.test(label.trim())) {\n          let g = \'\';\n          if (group && group.getAttribute(\'aria-labelledby\'))\n            g = group.getAttribute(\'aria-labelledby\').split(/\\s+/).map(i => txt(document.getElementById(i))).join(\' \');\n          if (!g && group) { const l = group.querySelector(\'legend, [class*=label]:not(label), h3, h4\'); if (l) g = txt(l); }\n          if (!g && el.id && document.getElementById(\'upload-label-\' + el.id)) g = txt(document.getElementById(\'upload-label-\' + el.id));\n          if (!g) g = (el.id || el.getAttribute(\'name\') || \'\').replace(/[_-]+/g, \' \');\n          label = g || label || txt(el.closest(\'div\'));\n        }\n        if (group && group.getAttribute(\'aria-required\') === \'true\') req = true;\n        out.push({id: mark(el), label: label.replace(/\\s*\\*\\s*$/, \'\'), required: req || reqOf(el, label), kind: \'file\', options: [], hint: \'\'});\n        continue;\n      }\n      if (t === \'radio\' || t === \'checkbox\') {\n        const name = el.getAttribute(\'name\');\n        const key = name ? \'n:\' + name : \'e:\' + mark(el);\n        if (seen.has(key)) continue; seen.add(key);\n        const group = name ? [...document.querySelectorAll(\'input[name="\' + CSS.escape(name) + \'"]\')] : [el];\n        const optLabel = i => { if (i.id) { const l = document.querySelector(\'label[for="\' + CSS.escape(i.id) + \'"]\'); if (l) return txt(l); }\n                                const l = i.closest(\'label\'); if (l) return txt(l); return i.value || i.getAttribute(\'aria-label\') || \'\'; };\n        if (group.length === 1 && t === \'checkbox\') {\n          const label = optLabel(el);\n          if (!vis(el) && !vis(el.closest(\'label\'))) continue;\n          out.push({id: mark(el), label: label.replace(/\\s*\\*\\s*$/, \'\'), required: reqOf(el, label), kind: \'check\', options: [], hint: \'\'});\n          continue;\n        }\n        const fs = el.closest(\'fieldset\');\n        let q = fs ? txt(fs.querySelector(\'legend\')) : \'\';\n        if (!q) { const box = el.closest(\'.field, .form-group, .application-question, .question, [role=radiogroup], [role=group], li, [class*=question], [class*=field]\');\n                  if (box) { const l = box.querySelector(\'label:not(:has(input)), legend, .label, [class*=label]:not(label:has(input))\'); if (l) q = txt(l); } }\n        const required = group.some(i => i.required || i.getAttribute(\'aria-required\') === \'true\') || /\\*\\s*$/.test(q);\n        out.push({id: mark(group[0]), label: q.replace(/\\s*\\*\\s*$/, \'\'), required, kind: t, hint: \'\',\n                  options: group.map(i => ({id: mark(i), text: optLabel(i)}))});\n        continue;\n      }\n      // React-select (new Greenhouse, Ashby…) keeps a hidden twin input for validation next to each dropdown:\n      // it is not a question of its own.\n      if (el.getAttribute(\'aria-hidden\') === \'true\' || (el.tabIndex === -1 && getComputedStyle(el).opacity === \'0\')) continue;\n      if (!vis(el)) continue;\n      const label = labelOf(el);\n      const clean = label.replace(/\\s*\\*\\s*$/, \'\').replace(/\\s*\\(required\\)\\s*$/i, \'\');\n      if (tag === \'select\') {\n        const opts = [...el.options].filter(o => o.value !== \'\' && !/^(select|choose|please select|--)/i.test(o.text.trim())).map(o => ({id: \'\', text: o.text.trim()}));\n        out.push({id: mark(el), label: clean, required: reqOf(el, label), kind: \'select\', options: opts, hint: \'\'});\n        continue;\n      }\n      if (el.getAttribute(\'role\') === \'combobox\' || el.getAttribute(\'aria-autocomplete\') === \'list\') {\n        let req = reqOf(el, label);\n        for (let box = el.parentElement, i = 0; box && i < 6 && !req; box = box.parentElement, i++)\n          if (box.querySelector(\'input[aria-hidden="true"][required]\')) req = true;\n        out.push({id: mark(el), label: clean, required: req, kind: \'combobox\', options: [], hint: \'\', lazy: true});\n        continue;\n      }\n      const kind = tag === \'textarea\' ? \'textarea\' : ([\'date\', \'number\', \'email\', \'tel\', \'url\', \'time\'].includes(t) ? t : \'text\');\n      out.push({id: mark(el), label: clean, required: reqOf(el, label), kind, options: [], hint: el.getAttribute(\'placeholder\') || \'\'});\n    }\n  }\n  if (!gform) for (const o of out) {                // the element\'s own id/name (e.g. Greenhouse \'start-month--0\')\n    const el = document.querySelector(\'[data-ja="\' + o.id + \'"]\');\n    o.name = el ? (el.id || el.getAttribute(\'name\') || \'\') : \'\';\n  }\n  const buttons = [...document.querySelectorAll(\'button, [role=button], input[type=submit], input[type=button], a[role=button]\')]\n    .filter(vis).map(b => ({id: mark(b), text: (txt(b) || b.value || b.getAttribute(\'aria-label\') || \'\').slice(0, 60)}));\n  return {gform, fields: out, buttons};\n}\n'
HURDLE_JS = "\n() => {\n  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 20 && r.height > 20 && s.visibility !== 'hidden' && s.display !== 'none'; };\n  const body = (document.body ? document.body.innerText : '').slice(0, 20000);\n  const frames = [...document.querySelectorAll('iframe')].map(f => ({src: f.src || '', vis: vis(f)}));\n  const pw = [...document.querySelectorAll('input[type=password]')].some(vis);\n  return {body, frames, pw, title: document.title, host: location.host, href: location.href};\n}\n"

def settle(page, timeout_ms: int=15000) -> None:
    try:
        page.wait_for_load_state('domcontentloaded', timeout=timeout_ms)
        page.wait_for_load_state('load', timeout=timeout_ms)
    except Exception:
        pass
    page.wait_for_timeout(600)

def safe_eval(page, js: str, tries: int=6):
    for i in range(tries):
        try:
            return page.evaluate(js)
        except Exception as exc:
            msg = str(exc)
            if i == tries - 1 or not re.search('context was destroyed|navigat|Cannot find context|Target closed', msg):
                raise
            settle(page)

def read_page(page) -> Tuple[List[Tuple[Field, Dict]], List[Dict], bool]:
    data = safe_eval(page, READ_JS)
    fields = []
    for raw in data['fields']:
        f = Field(id=raw['id'], label=raw['label'] or '', kind=raw['kind'], required=bool(raw['required']), options=[o['text'] for o in raw.get('options') or [] if o.get('text')], hint=raw.get('hint') or '', name=raw.get('name') or '')
        fields.append((f, raw))
    return (fields, data['buttons'], data['gform'])

def detect_hurdle(page) -> Optional[Tuple[str, str]]:
    h = safe_eval(page, HURDLE_JS)
    body = h['body']
    if h['host'].endswith('accounts.google.com') or 'ServiceLogin' in h['href']:
        return ('login', 'Google wants you signed in to open this form. Sign in to Google in the Jarbis browser (Career sites → Hurdles → Open browser), then press Done.')
    if re.search('(you need permission|sign in to continue|to fill out this form,? you must be signed in|you must be signed in to)', body, re.I):
        return ('login', 'The form needs you signed in. Sign in in the Jarbis browser, then press Done.')
    if re.search('no longer accepting responses|this form is closed|position (has been )?(filled|closed)|job (is )?no longer (available|open)|this job (posting )?(has expired|is closed)', body, re.I):
        return ('closed', 'The form or job is closed. Nothing to do; skip it.')
    for f in h['frames']:
        src = f['src']
        if not f['vis']:
            continue
        if 'recaptcha' in src and 'anchor' in src and ('size=invisible' not in src) or 'recaptcha/api2/bframe' in src or 'hcaptcha.com' in src or ('challenges.cloudflare.com' in src) or ('arkoselabs' in src):
            return ('captcha', "The page shows a CAPTCHA. Open the form, solve it and finish the form yourself, then press 'I applied myself'.")
    if h['pw']:
        if re.search('create (an |your )?account|sign ?up|register|new user', body, re.I):
            return ('account_creation', 'The site wants you to create an account. Create it yourself in the Job Assistant browser (never with a password the assistant sees), then press Done.')
        return ('login', 'The site wants you to sign in. Sign in yourself in the Jarbis browser, then press Done.')
    return None
UPLOADING = re.compile('analy[sz]ing (your )?(resume|cv)|uploading|parsing (your )?(resume|cv)', re.I)

def wait_for_upload(page, seconds: float=45.0, step: float=0.5) -> bool:
    import time as _t
    end = _t.time() + seconds
    _t.sleep(1.0)
    while _t.time() < end:
        try:
            body = page.evaluate("() => document.body ? document.body.innerText : ''") or ''
        except Exception:
            return True
        if not UPLOADING.search(body):
            return True
        _t.sleep(step)
    return False

def _loc(page, fid: str):
    return page.locator(f'[data-ja="{fid}"]').first

def fill_field(page, f: Field, raw: Dict, value) -> str:
    k = f.kind
    if k in ('text', 'textarea', 'email', 'tel', 'url', 'number', 'time'):
        el = _loc(page, f.id)
        el.fill(str(value))
        return str(value)
    if k == 'date':
        _loc(page, f.id).fill(str(value))
        return str(value)
    if k == 'gdate':
        y, m, d = str(value).split('-')
        for part, v in (('day', d), ('month', m), ('year', y)):
            _loc(page, raw['parts'][part]).fill(v)
        return str(value)
    if k == 'file':
        path = value
        _loc(page, f.id).set_input_files(path)
        if not wait_for_upload(page):
            return f'file: {path.rsplit('/', 1)[-1]} (the site was still reading it after 45 s: wait for that to finish before Submit)'
        return f'file: {path.rsplit('/', 1)[-1]}'
    if k in ('radio', 'checkbox'):
        wanted = value if isinstance(value, list) else [value]
        done = []
        for opt in raw.get('options') or []:
            if opt.get('text') in wanted:
                el = _loc(page, opt['id'])
                if el.evaluate('e => e.tagName.toLowerCase()') == 'input':
                    el.evaluate('e => { if (!e.checked) e.click(); }')
                elif el.get_attribute('aria-checked') != 'true':
                    el.click()
                done.append(opt['text'])
        return ' | '.join(done)
    if k == 'check':
        _loc(page, f.id).evaluate('e => { if (!e.checked) e.click(); }')
        return 'ticked'
    if k == 'select':
        _loc(page, f.id).select_option(label=str(value))
        return str(value)
    if k == 'gdropdown':
        _loc(page, f.id).click()
        page.wait_for_timeout(500)
        opt = page.locator(f'[role=option][data-value={json.dumps(str(value))}] >> visible=true').last
        opt.click()
        page.wait_for_timeout(400)
        return str(value)
    if k == 'combobox':
        return fill_combobox(page, f, value)
    raise ValueError(f"can't fill a {k} field")
SEARCH_AT = 100

def combobox_options(page, f: Field) -> List[str]:
    el = _loc(page, f.id)
    el.click()
    page.wait_for_timeout(600)
    texts = page.locator('[role=option] >> visible=true').all_inner_texts()
    if not texts:
        el.focus()
        el.press('ArrowDown')
        page.wait_for_timeout(900)
        texts = page.locator('[role=option] >> visible=true').all_inner_texts()
    close_combobox(page)
    return [t.strip() for t in texts if t.strip()][:200]

def _norm_opt(t: str) -> str:
    return re.sub('[^a-z0-9]+', ' ', (t or '').lower()).strip()

def pick_visible_option(texts: List[str], wanted: str) -> Optional[int]:
    w = _norm_opt(wanted)
    norms = [_norm_opt(t) for t in texts]
    for i, n in enumerate(norms):
        if n == w:
            return i
    near = [i for i, n in enumerate(norms) if w and (w in n or (n and n in w))]
    if len(near) == 1:
        return near[0]
    starts = [i for i in near if norms[i].startswith(w)]
    if len(starts) == 1:
        return starts[0]
    if len(texts) == 1:
        return 0
    return None

def fill_combobox(page, f: Field, value) -> str:
    wanted, search = (value.get('value'), value.get('search')) if isinstance(value, dict) else (str(value), None)
    el = _loc(page, f.id)
    el.click()
    page.wait_for_timeout(400)
    if search:
        el.press_sequentially(str(search), delay=40)
        page.wait_for_timeout(1800)
    opts = page.locator('[role=option] >> visible=true')
    texts = [t.strip() for t in opts.all_inner_texts()]
    if not texts:
        page.wait_for_timeout(700)
        texts = [t.strip() for t in opts.all_inner_texts()]
        if not texts and (not search):
            el.click()
            page.wait_for_timeout(700)
            texts = [t.strip() for t in opts.all_inner_texts()]
    i = pick_visible_option(texts, str(wanted))
    if i is None:
        close_combobox(page)
        raise ValueError(f"no option matching '{wanted}'" + (f" after searching '{search}'" if search else ''))
    chosen = texts[i]
    opts.nth(i).click()
    page.wait_for_timeout(300)
    return chosen

def close_combobox(page) -> None:
    page.mouse.click(2, 2)
    page.wait_for_timeout(200)

def next_button(buttons: List[Dict]) -> Optional[Dict]:
    for b in buttons:
        t = (b['text'] or '').strip()
        if NEXTY.match(t) and (not SUBMITTY.search(t)):
            return b
    return None

def has_submit(buttons: List[Dict]) -> bool:
    return any((SUBMITTY.search(b['text'] or '') for b in buttons))

def click_next(page, button: Dict) -> None:
    t = button['text'] or ''
    if SUBMITTY.search(t) or not NEXTY.match(t.strip()):
        raise RuntimeError(f"refusing to click '{t}': only Next/Continue are ever pressed")
    _loc(page, button['id']).click()
ERRORS_JS = '() => {\n  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);\n                      return r.width > 0 && r.height > 0 && s.visibility !== \'hidden\' && s.display !== \'none\'; };\n  const out = [];\n  for (const el of document.querySelectorAll(\'[role=alert], .helper-text--error, [class*="error-message"], [class*="field-error"], [id$="-error"]\')) {\n    const t = (el.innerText || \'\').replace(/\\s+/g, \' \').trim();\n    if (t && t.length < 200 && vis(el) && !out.includes(t)) out.push(t);\n  }\n  return out.slice(0, 10);\n}'

def validation_errors(page) -> List[str]:
    try:
        return page.evaluate(ERRORS_JS) or []
    except Exception:
        return []

def captcha_showing(page) -> bool:
    try:
        return bool(page.evaluate("() => [...document.querySelectorAll('iframe')].some(f => {\n            const r = f.getBoundingClientRect();\n            return /recaptcha\\/.*bframe|hcaptcha|challenges\\.cloudflare|turnstile/i.test(f.src || '') && r.width > 100 && r.height > 100; })"))
    except Exception:
        return False
SUBMIT_TEXT = re.compile('^(submit|submit application|submit your application|submit form|apply|apply now|send|send application|send my application|finish and submit)$', re.I)
NOT_SUBMIT = re.compile('save|draft|create|register|sign ?up|log ?in|sign ?in|back|previous|clear|cancel', re.I)
CONFIRMED = re.compile("your response has been recorded|thank(s| you) for (applying|your application|your interest|submitting)|application (has been |was )?(successfully )?(submitted|received|sent)|we(’|')?ve received your application|we have received your application|successfully (submitted|applied)|you(’|')?ve (successfully )?applied|your application is (complete|on its way)|your application was sent|applied successfully|application sent", re.I)

def submit_button(buttons: List[Dict]) -> Optional[Dict]:
    for b in buttons:
        t = (b['text'] or '').strip()
        if SUBMIT_TEXT.match(t) and (not NOT_SUBMIT.search(t)):
            return b
    return None

def click_submit(page, button: Dict) -> None:
    t = (button['text'] or '').strip()
    if not SUBMIT_TEXT.match(t) or NOT_SUBMIT.search(t):
        raise RuntimeError(f"refusing to click '{t}': not a submit button")
    _loc(page, button['id']).click()

def confirmation(page, timeout_ms: int=20000) -> Tuple[str, str]:
    waited = 0
    text = ''
    while waited <= timeout_ms:
        try:
            text = page.evaluate("() => document.body ? document.body.innerText : ''") or ''
        except Exception:
            text = ''
        if CONFIRMED.search(text) or ('formResponse' in page.url and 'recorded' in text.lower()):
            m = CONFIRMED.search(text)
            return ('confirmed', text[max(0, (m.start() if m else 0) - 200):(m.end() if m else 0) + 400].strip())
        errs = validation_errors(page) if waited >= 2000 else []
        if errs:
            return ('rejected', ' / '.join(errs[:3]))
        if waited >= 2000 and captcha_showing(page):
            return ('rejected', 'a CAPTCHA challenge appeared after Submit (never solved by the assistant)')
        page.wait_for_timeout(1000)
        waited += 1000
    return ('unclear', re.sub('\\s+', ' ', text)[:1500])

def gform_upload(page, f: Field, path: str) -> bool:
    name = path.rsplit('/', 1)[-1]
    item = _loc(page, f.id)
    try:
        item.get_by_text(re.compile('add file', re.I)).first.click()
        page.wait_for_timeout(2500)
        for frame in page.frames:
            if 'picker' not in frame.url and 'docs.google.com/picker' not in frame.url:
                continue
            browse = frame.get_by_text(re.compile('^\\s*browse\\s*$', re.I)).first
            with page.expect_file_chooser(timeout=15000) as fc:
                browse.click()
            fc.value.set_files(path)
            for _ in range(40):
                page.wait_for_timeout(1000)
                if name.lower() in (item.inner_text() or '').lower():
                    return True
        page.keyboard.press('Escape')
    except Exception:
        try:
            page.keyboard.press('Escape')
        except Exception:
            pass
    return False
