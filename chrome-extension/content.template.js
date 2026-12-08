// Job Assistant filler: reads the form on this page, gets your answers from the Job Assistant, fills them in.
// It never presses Submit. Confirmations (and errors after you press Submit) are reported back to the dashboard.
// The page reader below is the same one the Job Assistant's own browser uses (app/forms/page.py READ_JS).
(() => {
if (window.__jaLoaded) return;
window.__jaLoaded = true;

const READ = /*READ_JS*/;

// "Scan this page" (8 Dec 2026): the same reader Jarbis's own browser uses (app/postscan.py SCAN_JS).
window.__jaScan = /*SCAN_JS*/;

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
