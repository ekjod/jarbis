// Job Assistant filler: reads the form on this page, gets your answers from the Job Assistant, fills them in.
// It never presses Submit. Confirmations (and errors after you press Submit) are reported back to the dashboard.
// The page reader below is the same one the Job Assistant's own browser uses (app/forms/page.py READ_JS).
(() => {
if (window.__jaLoaded) return;
window.__jaLoaded = true;

const READ = () => {
  const out = []; let n = 0;
  const vis = el => { if (!el) return false; const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const mark = el => { let id = el.getAttribute('data-ja'); if (!id) { id = 'ja' + Date.now().toString(36) + '-' + (n++); el.setAttribute('data-ja', id); } return id; };
  const gform = !!document.querySelector('form[action*="formResponse"]') || /docs\.google\.com$/.test(location.host);
  if (gform) {
    for (const item of document.querySelectorAll('div[role=listitem]')) {
      const h = item.querySelector('[role=heading]'); if (!h || !vis(item)) continue;
      const raw = txt(h);
      const label = raw.replace(/\s*\*\s*$/, '');
      const required = !!item.querySelector('[aria-label="Required question"], [aria-required="true"]') || /\*\s*$/.test(raw);
      const descEl = h.parentElement && h.parentElement.parentElement ? h.parentElement.parentElement.querySelector('[id$="-desc"], .gubaDc') : null;
      const hint = descEl ? txt(descEl) : '';
      const groups = item.querySelectorAll('[role=radiogroup]');
      const radios = item.querySelectorAll('[role=radio]');
      const checks = item.querySelectorAll('[role=checkbox]');
      const listbox = item.querySelector('[role=listbox]');
      const base = {label, required, hint};
      if (groups.length > 1 || item.querySelector('[role=grid], table')) { out.push({...base, id: mark(item), kind: 'grid', options: []}); continue; }
      if (radios.length) {
        out.push({...base, id: mark(item), kind: 'radio', options: [...radios].map(r => ({id: mark(r), text: r.getAttribute('data-value') || r.getAttribute('aria-label') || txt(r)}))});
        continue;
      }
      if (checks.length) {
        out.push({...base, id: mark(item), kind: 'checkbox', options: [...checks].map(r => ({id: mark(r), text: r.getAttribute('data-answer-value') || r.getAttribute('aria-label') || txt(r)}))});
        continue;
      }
      if (listbox) {
        const opts = [...listbox.querySelectorAll('[role=option]')].map(o => o.getAttribute('data-value')).filter(v => v && !/^choose$/i.test(v));
        out.push({...base, id: mark(listbox), kind: 'gdropdown', options: opts.map(t => ({id: '', text: t}))});
        continue;
      }
      const day = item.querySelector('input[aria-label*="Day" i]'), month = item.querySelector('input[aria-label*="Month" i]'), year = item.querySelector('input[aria-label*="Year" i]');
      if (day && month && year) { out.push({...base, id: mark(item), kind: 'gdate', parts: {day: mark(day), month: mark(month), year: mark(year)}, options: []}); continue; }
      const ta = item.querySelector('textarea');
      if (ta) { out.push({...base, id: mark(ta), kind: 'textarea', options: []}); continue; }
      const inp = item.querySelector('input[type=text], input[type=email], input[type=number], input[type=tel], input[type=url], input[type=date], input[type=time], input:not([type])');
      if (inp) {
        const t = (inp.getAttribute('type') || 'text').toLowerCase();
        out.push({...base, id: mark(inp), kind: ['date', 'number', 'email', 'time', 'tel', 'url'].includes(t) ? t : 'text', options: []});
        continue;
      }
      if (/add file|upload/i.test(txt(item))) { out.push({...base, id: mark(item), kind: 'gfile', options: []}); continue; }
      out.push({...base, id: mark(item), kind: 'unsupported', options: []});
    }
  } else {
    const labelOf = el => {
      let t = '';
      if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = txt(l); }
      if (!t && el.getAttribute('aria-labelledby')) t = el.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(document.getElementById(i))).join(' ');
      if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
      if (!t) t = el.getAttribute('aria-label') || '';
      if (!t) { const box = el.closest('.field, .form-group, .application-question, .question, li, fieldset, [class*=field], [class*=question]');
                if (box) { const l = box.querySelector('label, legend, .label, [class*=label], .text'); if (l) t = txt(l); } }
      if (!t) t = el.getAttribute('placeholder') || el.getAttribute('name') || '';
      return t.trim();
    };
    const reqOf = (el, label) => el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$|\*\s/.test(label) || /\(required\)/i.test(label);
    const seen = new Set();
    for (const el of document.querySelectorAll('input, textarea, select, [role=combobox]')) {
      if (el.closest('[data-ja-skip]')) continue;
      const tag = el.tagName.toLowerCase();
      const t = (el.getAttribute('type') || (tag === 'input' ? 'text' : tag)).toLowerCase();
      if (['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(t)) continue;
      if (t === 'file') {
        let label = labelOf(el) || '';
        let req = false;
        // new Greenhouse (22 Nov 2026: CVs were never attached): the input's own label is just "Attach"; the
        // question ("Resume/CV*") labels the surrounding group
        const group = el.closest('[role=group][aria-labelledby], fieldset, [class*=file-upload]');
        if (!label || /^(attach|upload|choose( a)? file|browse|select file|add file|drop files?.*)$/i.test(label.trim())) {
          let g = '';
          if (group && group.getAttribute('aria-labelledby'))
            g = group.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(document.getElementById(i))).join(' ');
          if (!g && group) { const l = group.querySelector('legend, [class*=label]:not(label), h3, h4'); if (l) g = txt(l); }
          if (!g && el.id && document.getElementById('upload-label-' + el.id)) g = txt(document.getElementById('upload-label-' + el.id));
          if (!g) g = (el.id || el.getAttribute('name') || '').replace(/[_-]+/g, ' ');
          label = g || label || txt(el.closest('div'));
        }
        if (group && group.getAttribute('aria-required') === 'true') req = true;
        out.push({id: mark(el), label: label.replace(/\s*\*\s*$/, ''), required: req || reqOf(el, label), kind: 'file', options: [], hint: ''});
        continue;
      }
      if (t === 'radio' || t === 'checkbox') {
        const name = el.getAttribute('name');
        const key = name ? 'n:' + name : 'e:' + mark(el);
        if (seen.has(key)) continue; seen.add(key);
        const group = name ? [...document.querySelectorAll('input[name="' + CSS.escape(name) + '"]')] : [el];
        const optLabel = i => { if (i.id) { const l = document.querySelector('label[for="' + CSS.escape(i.id) + '"]'); if (l) return txt(l); }
                                const l = i.closest('label'); if (l) return txt(l); return i.value || i.getAttribute('aria-label') || ''; };
        if (group.length === 1 && t === 'checkbox') {
          const label = optLabel(el);
          if (!vis(el) && !vis(el.closest('label'))) continue;
          out.push({id: mark(el), label: label.replace(/\s*\*\s*$/, ''), required: reqOf(el, label), kind: 'check', options: [], hint: ''});
          continue;
        }
        const fs = el.closest('fieldset');
        let q = fs ? txt(fs.querySelector('legend')) : '';
        if (!q) { const box = el.closest('.field, .form-group, .application-question, .question, [role=radiogroup], [role=group], li, [class*=question], [class*=field]');
                  if (box) { const l = box.querySelector('label:not(:has(input)), legend, .label, [class*=label]:not(label:has(input))'); if (l) q = txt(l); } }
        const required = group.some(i => i.required || i.getAttribute('aria-required') === 'true') || /\*\s*$/.test(q);
        out.push({id: mark(group[0]), label: q.replace(/\s*\*\s*$/, ''), required, kind: t, hint: '',
                  options: group.map(i => ({id: mark(i), text: optLabel(i)}))});
        continue;
      }
      // React-select (new Greenhouse, Ashby…) keeps a hidden twin input for validation next to each dropdown:
      // it is not a question of its own.
      if (el.getAttribute('aria-hidden') === 'true' || (el.tabIndex === -1 && getComputedStyle(el).opacity === '0')) continue;
      if (!vis(el)) continue;
      const label = labelOf(el);
      const clean = label.replace(/\s*\*\s*$/, '').replace(/\s*\(required\)\s*$/i, '');
      if (tag === 'select') {
        const opts = [...el.options].filter(o => o.value !== '' && !/^(select|choose|please select|--)/i.test(o.text.trim())).map(o => ({id: '', text: o.text.trim()}));
        out.push({id: mark(el), label: clean, required: reqOf(el, label), kind: 'select', options: opts, hint: ''});
        continue;
      }
      if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete') === 'list') {
        let req = reqOf(el, label);
        for (let box = el.parentElement, i = 0; box && i < 6 && !req; box = box.parentElement, i++)
          if (box.querySelector('input[aria-hidden="true"][required]')) req = true;
        out.push({id: mark(el), label: clean, required: req, kind: 'combobox', options: [], hint: '', lazy: true});
        continue;
      }
      const kind = tag === 'textarea' ? 'textarea' : (['date', 'number', 'email', 'tel', 'url', 'time'].includes(t) ? t : 'text');
      out.push({id: mark(el), label: clean, required: reqOf(el, label), kind, options: [], hint: el.getAttribute('placeholder') || ''});
    }
  }
  if (!gform) for (const o of out) {                // the element's own id/name (e.g. Greenhouse 'start-month--0')
    const el = document.querySelector('[data-ja="' + o.id + '"]');
    o.name = el ? (el.id || el.getAttribute('name') || '') : '';
  }
  const buttons = [...document.querySelectorAll('button, [role=button], input[type=submit], input[type=button], a[role=button]')]
    .filter(vis).map(b => ({id: mark(b), text: (txt(b) || b.value || b.getAttribute('aria-label') || '').slice(0, 60)}));
  return {gform, fields: out, buttons};
};

// "Scan this page" (8 Dec 2026): the same reader Jarbis's own browser uses (app/postscan.py SCAN_JS).
window.__jaScan = async (opts) => {
  opts = opts || {};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/;
  const SEL = '[data-urn*="urn:li:activity"], [data-id*="urn:li:activity"], [data-urn*="urn:li:ugcPost"], ' +
              '.feed-shared-update-v2, [role="article"], article';
  const expand = () => {
    let n = 0;
    for (const b of document.querySelectorAll('button, [role="button"]')) {
      const t = ((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")).trim().toLowerCase();
      if (/^(…|\.\.\.)?\s*(see )?more\b/.test(t) || /see more, visually reveals/.test(t) ||
          (b.className && String(b.className).includes("see-more"))) {
        if (/more (results|posts|jobs|comments|replies)/.test(t)) continue;
        try { b.click(); n++; } catch (e) {}
      }
    }
    return n;
  };
  const scrolls = Math.min(Number(opts.scrolls) || 0, 30);
  for (let i = 0; i < scrolls; i++) {
    expand();
    window.scrollBy(0, Math.round(window.innerHeight * 0.9));
    await sleep(Number(opts.pause) || 1500);
  }
  expand();
  await sleep(700);
  const chosen = [], posts = [];
  for (const el of document.querySelectorAll(SEL)) {
    if (chosen.some(c => c.contains(el))) continue;            // inside a post already taken (reposts, comments)
    const text = (el.innerText || "").trim();
    if (text.length < 60 || text.length > 15000) continue;
    chosen.push(el);
    const holder = el.matches('[data-urn], [data-id]') ? el : (el.closest('[data-urn], [data-id]') || el);
    const urn = ((holder.getAttribute("data-urn") || holder.getAttribute("data-id") || "")
                  .match(/urn:li:(activity|ugcPost):\d+/) || [""])[0];
    let link = urn ? "https://www.linkedin.com/feed/update/" + urn + "/" : "";
    if (!link) {
      const a = el.querySelector('a[href*="/feed/update/"], a[href*="/posts/"]');
      if (a) link = a.href.split("?")[0];
    }
    const author = (el.querySelector('.update-components-actor__title, .update-components-actor__name, ' +
                                     '.feed-shared-actor__name, h2, h3') || {}).innerText || "";
    if (opts.all || EMAIL.test(text)) posts.push({text: text.slice(0, 15000), url: link, author: author.trim().slice(0, 200)});
  }
  if (!chosen.length) {                                          // not a feed: the page itself as one post
    const text = (document.body ? document.body.innerText : "").trim();
    if (text.length >= 60 && (opts.all || EMAIL.test(text)))
      posts.push({text: text.slice(0, 20000), url: location.href, author: document.title.slice(0, 200)});
  }
  return {url: location.href, title: document.title, total: chosen.length || (posts.length ? 1 : 0),
          posts: posts.slice(0, Number(opts.max) || 60)};
};

const CONFIRMED = /your response has been recorded|thank(s| you) for (applying|your application|your interest|submitting)|application (has been |was )?(successfully )?(submitted|received|sent)|we(’|')?ve received your application|we have received your application|successfully (submitted|applied)|you(’|')?ve (successfully )?applied|your application is (complete|on its way)|your application was sent|applied successfully|application sent/i;
const SUBMIT_ERROR = /[^\n]{0,120}(there was an? (error|problem)|something went wrong|please try again|could ?n[o']t (be )?submit|unable to submit|failed to submit|error submitting|submission failed|verification failed|please wait for (your )?(resume|cv|file)|(this|the) field is required|is required\b|please (complete|fill|select) (this|all|the required)|invalid (phone|email|number))[^\n]{0,160}/ig;
const UPLOADING = /analy[sz]ing (your )?(resume|cv)|uploading|parsing (your )?(resume|cv)/i;

const sleep = ms => new Promise(r => setTimeout(r, ms));
const send = msg => new Promise(res => chrome.runtime.sendMessage(msg, r => res(r || {ok: false, error: "no answer"})));
const body = () => (document.body ? document.body.innerText : "");
const byJa = id => document.querySelector('[data-ja="' + id + '"]');
const norm = t => (t || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };

// ---------- the little panel ----------
let panel;
function show(html, tone) {
  if (!panel) {
    panel = document.createElement("div");
    panel.setAttribute("data-ja-skip", "1");
    panel.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:340px;padding:12px 14px;" +
      "border-radius:10px;font:13px/1.4 -apple-system,system-ui,sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.25);" +
      "background:#fff;color:#222;border-left:5px solid #1a7f37";
    document.documentElement.appendChild(panel);
  }
  panel.style.borderLeftColor = tone === "bad" ? "#b42318" : tone === "wait" ? "#9a6700" : "#1a7f37";
  panel.innerHTML = '<div style="font-weight:600;margin-bottom:4px">Jarbis</div>' + html +
    '<div style="text-align:right;margin-top:6px"><a href="#" data-ja-close style="color:#777;font-size:11px">close</a></div>';
  panel.querySelector("[data-ja-close]").onclick = e => { e.preventDefault(); panel.remove(); panel = null; };
}
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

const PORTALS = /(^|\.)(linkedin\.com|naukri\.com|iimjobs\.com)$/i;

function fillButton(label) {
  const old = document.querySelector("[data-ja-fillbtn]");
  if (old) { if (label) old.textContent = label; return; }
  const b = document.createElement("button");
  b.textContent = label || "Fill with Jarbis";
  b.setAttribute("data-ja-fillbtn", "1"); b.setAttribute("data-ja-skip", "1"); b.type = "button";
  b.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483646;padding:9px 14px;border:0;border-radius:20px;" +
    "background:#1a7f37;color:#fff;font:600 13px -apple-system,system-ui,sans-serif;cursor:pointer;box-shadow:0 3px 12px rgba(0,0,0,.25)";
  if (panel) b.style.bottom = "auto", b.style.top = "16px";      // keep clear of the panel
  b.onclick = () => { b.remove(); fill(); };
  document.documentElement.appendChild(b);
}

// ---------- putting values in ----------
function setValue(el, v) {
  const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype
    : el.tagName === "SELECT" ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value").set;
  el.focus();
  setter.call(el, v);
  el.dispatchEvent(new Event("input", {bubbles: true}));
  el.dispatchEvent(new Event("change", {bubbles: true}));
  el.dispatchEvent(new Event("blur", {bubbles: true}));
}

function pick(texts, wanted) {           // same rule as the Job Assistant: exact, else the only near match
  const w = norm(wanted), ns = texts.map(norm);
  let i = ns.indexOf(w); if (i >= 0) return i;
  const near = ns.map((n, k) => (w && (n.includes(w) || (n && w.includes(n)))) ? k : -1).filter(k => k >= 0);
  if (near.length === 1) return near[0];
  const starts = near.filter(k => ns[k].startsWith(w)); if (starts.length === 1) return starts[0];
  return texts.length === 1 ? 0 : -1;
}

async function putCv(el, appId) {
  const r = await send({type: "cv", appId});
  if (!r.ok) return "CV: " + r.error;
  const bytes = Uint8Array.from(atob(r.b64), c => c.charCodeAt(0));
  const dt = new DataTransfer();
  dt.items.add(new File([bytes], r.name, {type: "application/pdf"}));
  el.files = dt.files;
  el.dispatchEvent(new Event("input", {bubbles: true}));
  el.dispatchEvent(new Event("change", {bubbles: true}));
  await sleep(1000);
  for (let t = 0; t < 90 && UPLOADING.test(body()); t++) await sleep(500);   // Lever: "Analyzing resume..."
  return UPLOADING.test(body()) ? "the site is still reading your CV: wait for it before Submit" : null;
}

async function put(f, a, appId) {
  const el = byJa(f.id), v = a.value;
  const k = f.kind;
  if (["text", "textarea", "email", "tel", "url", "number", "time", "date"].includes(k)) { setValue(el, String(v)); return; }
  if (k === "gdate") { const [y, m, d] = String(v).split("-"); setValue(byJa(f.parts.day), d); setValue(byJa(f.parts.month), m); setValue(byJa(f.parts.year), y); return; }
  if (k === "file") return putCv(el, appId);
  if (k === "radio" || k === "checkbox") {
    const wanted = Array.isArray(v) ? v : [v];
    for (const o of f.options || []) {
      if (!wanted.includes(o.text)) continue;
      const oe = byJa(o.id); if (!oe) continue;
      if (oe.tagName === "INPUT") { if (!oe.checked) oe.click(); }
      else if (oe.getAttribute("aria-checked") !== "true") oe.click();
    }
    return;
  }
  if (k === "check") { if (!el.checked) el.click(); return; }
  if (k === "select") {
    const opts = [...el.options], i = pick(opts.map(o => o.text.trim()), String(v));
    if (i < 0) return "pick \"" + v + "\" in \"" + f.label + "\"";
    setValue(el, opts[i].value); return;
  }
  if (k === "gdropdown") {
    el.click(); await sleep(500);
    const opts = [...document.querySelectorAll('[role=option][data-value]')].filter(o => o.getAttribute("data-value") === String(v) && visible(o));
    if (!opts.length) { document.body.click(); return "pick \"" + v + "\" in \"" + f.label + "\""; }
    opts[opts.length - 1].click(); await sleep(400); return;
  }
  if (k === "combobox") {
    const wanted = typeof v === "object" ? v.value : String(v), search = typeof v === "object" && v.search ? v.search : wanted;
    el.click(); el.focus(); setValue(el, search); await sleep(900);
    const opts = [...document.querySelectorAll("[role=option]")].filter(visible);
    const i = pick(opts.map(o => o.innerText.trim()), wanted);
    if (i < 0) return "pick \"" + wanted + "\" in \"" + f.label + "\"";
    opts[i].click(); await sleep(300); return;
  }
}

// ---------- the whole page ----------
let filledAt = 0, baseErrors = new Set(), confirmedBefore = false, busy = false;

async function fill() {
  if (busy) return; busy = true;
  try {
    show("Reading the form…", "wait");
    // LinkedIn Easy Apply, Naukri and iimjobs ask their questions in a pop-up: read only that, not the page behind it
    const dialogs = [...document.querySelectorAll('[role=dialog], [aria-modal=true], dialog[open]')]
      .filter(d => visible(d) && d.querySelector("input, textarea, select"));
    const outside = [];
    if (dialogs.length) {
      const dlg = dialogs[dialogs.length - 1];
      for (const el of document.querySelectorAll("input, textarea, select, [role=combobox]"))
        if (!dlg.contains(el) && !el.hasAttribute("data-ja-skip")) { el.setAttribute("data-ja-skip", "1"); outside.push(el); }
    }
    let page;
    try { page = READ(); } finally { outside.forEach(el => el.removeAttribute("data-ja-skip")); }
    const fields = page.fields.filter(f => !(byJa(f.id) && byJa(f.id).closest("[data-ja-skip]")));
    if (!fields.length) { show("No form questions on this page yet. Open the application form and press the button again.", "bad"); fillButton(); return; }
    show("Getting your answers for " + fields.length + " questions…", "wait");
    const r = await send({type: "answers", body: {url: location.href, title: document.title, fields}});
    if (!r.ok) { show(esc(r.error), "bad"); fillButton(); return; }
    if (r.already) { show(esc(r.already)); return; }
    const byId = Object.fromEntries(fields.map(f => [f.id, f]));
    const left = [...(r.left || [])];
    const order = [...r.answers].sort((a, b) => (a.kind === "file" ? 0 : 1) - (b.kind === "file" ? 0 : 1));  // CV first
    let n = 0;
    for (const a of order) {
      const f = byId[a.id]; if (!f) continue;
      try { const note = await put(f, a, r.app_id); if (note) left.push(note); else n++; }
      catch (e) { left.push("\"" + f.label + "\": fill it yourself"); }
      await sleep(80);
    }
    filledAt = Date.now();
    if (/docs\.google\.com\/forms/.test(location.href))
      try { sessionStorage.setItem("ja-auto", "1"); } catch (e) {}    // a Google Form's next pages fill by themselves
    baseErrors = new Set((body().match(SUBMIT_ERROR) || []).map(s => s.trim()));
    confirmedBefore = CONFIRMED.test(body());
    show("Filled " + n + " of " + fields.length + " question" + (fields.length === 1 ? "" : "s") +
      (r.company ? " for <b>" + esc(r.company) + "</b>" : "") + "." +
      (r.ai_note ? "<br><span style='color:#9a6700'>" + esc(r.ai_note) + "</span>" : "") +
      (left.length ? "<br><br><b>Answer these yourself:</b><ul style='margin:4px 0 0 16px;padding:0'>" +
        left.slice(0, 10).map(x => "<li>" + esc(x) + "</li>").join("") + "</ul>" : "") +
      (/\b(next|continue|review)\b/i.test(page.buttons.map(b => b.text).join(" "))
        ? "<br>Press <b>Next</b> when it looks right, then the green button again for the next step."
        : "<br>Check everything, then press <b>Submit</b> yourself."));
    if (PORTALS.test(location.hostname) || dialogs.length) fillButton("Fill this step");
  } finally { busy = false; }
}
window.__jaFill = fill;

// ---------- after you press Submit ----------
setInterval(async () => {
  const t = body();
  if (CONFIRMED.test(t) && (filledAt || /formResponse|\/thanks/.test(location.href)) && !confirmedBefore) {
    const btn = document.querySelector("[data-ja-fillbtn]"); if (btn) btn.remove();
    confirmedBefore = true;
    const r = await send({type: "confirmed", body: {url: location.href, text: t.slice(0, 3000)}});
    if (r.ok && r.recorded) show("Submitted — recorded in Jarbis.");
    return;
  }
  if (filledAt) {
    const fresh = (t.match(SUBMIT_ERROR) || []).map(s => s.trim()).filter(s => !baseErrors.has(s));
    if (fresh.length) {
      fresh.forEach(s => baseErrors.add(s));
      send({type: "error", body: {url: location.href, errors: fresh.slice(0, 6)}});
    }
  }
}, 2000);

// ---------- on its own ----------
// The green button shows on any page that looks like an application form; the toolbar button works on every page.
function looksLikeApplication() {
  if (/docs\.google\.com\/forms\/.+\/viewform|jobs\.(eu\.)?lever\.co\/.+\/apply/.test(location.href)) return true;
  const inputs = [...document.querySelectorAll("input:not([type=hidden]):not([type=search]):not([type=submit]):not([type=button]), textarea, select")]
    .filter(e => visible(e) && !e.closest("[data-ja-skip]"));
  if (inputs.length < 2) return false;
  const words = /\b(apply|application|applicant|candidate|resume|cv|cover letter|screening|questionnaire|notice period|current ctc|expected ctc|years of experience|linkedin profile)\b/i;
  const hasFile = inputs.some(e => e.type === "file");
  const hasContact = inputs.some(e => e.type === "email" || e.type === "tel" || /e-?mail|phone|mobile|first name|full name/i.test((e.name || "") + " " + (e.id || "") + " " + (e.getAttribute("aria-label") || "") + " " + (e.placeholder || "")));
  return hasFile || (hasContact && words.test(document.title + " " + location.href + " " + body().slice(0, 4000))) ||
    (inputs.length >= 3 && words.test(document.title + " " + location.pathname));
}
const supported = looksLikeApplication();
if (CONFIRMED.test(body()) && /formResponse|\/thanks/.test(location.href)) {
  send({type: "confirmed", body: {url: location.href, text: body().slice(0, 3000)}})
    .then(r => { if (r.ok && r.recorded) show("Submitted — recorded in Jarbis."); });
} else if (location.hash.includes("ja-fill") || (sessionStorage.getItem("ja-auto") && READ().fields.length)) {
  setTimeout(fill, 800);                 // opened by the Job Assistant, or the next page of a form it filled
} else if (supported) {
  fillButton();
} else {
  // forms that appear later (a pop-up after "Apply", a page built by script): look again a few times
  let tries = 0;
  const again = setInterval(() => {
    if (++tries > 10 || filledAt || document.querySelector("[data-ja-fillbtn]")) return clearInterval(again);
    if (looksLikeApplication()) { fillButton(); clearInterval(again); }
  }, 3000);
}
})();
