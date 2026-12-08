const $ = id => document.getElementById(id);
const st = $("status"), btn = $("fill"), cap = $("capture"), scan = $("scan");
const send = msg => new Promise(res => chrome.runtime.sendMessage(msg, r => res(r || {ok: false, error: "no answer"})));
const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
let captureId = null;

chrome.runtime.sendMessage({type: "ping"}, r => {
  if (r && r.ok) { st.textContent = "Connected to Jarbis."; btn.disabled = false; cap.disabled = false; scan.disabled = false; }
  else { st.textContent = (r && r.error) || "Jarbis isn't running."; st.className = "bad"; }
});

btn.onclick = async () => {
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab || !/^https:\/\//.test(tab.url || "")) { st.textContent = "Open the application form first."; return; }
  try {
    await chrome.scripting.executeScript({target: {tabId: tab.id, allFrames: true}, files: ["content.js"]});
    // fill the frame that holds the form (career sites often put the form in an embedded frame)
    const counts = await chrome.scripting.executeScript({target: {tabId: tab.id, allFrames: true}, func: () =>
      [...document.querySelectorAll("input:not([type=hidden]):not([type=search]):not([type=submit]):not([type=button]), textarea, select")]
        .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).length});
    const best = counts.filter(c => c.result > 0).sort((a, b) => b.result - a.result)[0];
    if (!best) { st.textContent = "No form on this page yet: open the application form first."; st.className = "bad"; return; }
    await chrome.scripting.executeScript({target: {tabId: tab.id, frameIds: [best.frameId]},
                                          func: () => window.__jaFill && window.__jaFill()});
    window.close();
  } catch (e) {
    st.textContent = "Chrome won't let extensions into this page (" + (e.message || e) + ")."; st.className = "bad";
  }
};

// ---------- Capture this post (30 Nov 2026) ----------
// Runs in the page, only when you click: your selection, or the post around it if you selected just a line.
function grabPost() {
  const sel = window.getSelection();
  let text = sel ? sel.toString().trim() : "";
  if (sel && sel.rangeCount && text.length < 200) {
    let n = sel.getRangeAt(0).commonAncestorContainer;
    if (n && n.nodeType === 3) n = n.parentElement;
    const POST = '[role="article"], article, [data-urn], [data-id], .feed-shared-update-v2, .message-in, .message-out';
    let best = null;
    while (n && n !== document.body && n !== document.documentElement) {
      const t = (n.innerText || "").trim();
      if (t.length > 8000) break;                          // grew past one post (the whole feed or chat)
      if (t.length >= 120) best = n;
      if (n.matches && n.matches(POST) && t.length >= 120) { best = n; break; }
      n = n.parentElement;
    }
    if (best) text = best.innerText.trim();
  }
  return {text: text.slice(0, 20000), url: location.href, title: document.title};
}

function show(el, on) { el.style.display = on ? "block" : "none"; }

cap.onclick = async () => {
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab || !/^https?:\/\//.test(tab.url || "")) { st.textContent = "Open the page with the post first."; st.className = "bad"; return; }
  let got;
  try {
    const [r] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: grabPost});
    got = r && r.result;
  } catch (e) {
    st.textContent = "Chrome won't let extensions into this page (" + (e.message || e) + ")."; st.className = "bad"; return;
  }
  if (!got || got.text.length < 40) {
    st.textContent = "Select some text of the post first (a line is enough), then click again."; st.className = "bad"; return;
  }
  st.textContent = "Reading the post…"; st.className = "";
  const r = await send({type: "capture", body: got});
  if (!r.ok) { st.textContent = r.error; st.className = "bad"; return; }
  captureId = r.capture_id;
  const f = r.fields;
  for (const k of ["company", "role_title", "location", "posted"]) $("f_" + k).value = f[k] || "";
  const sel = $("f_apply_email");
  sel.innerHTML = r.emails_found.map(a => `<option ${a === f.apply_email ? "selected" : ""}>${esc(a)}</option>`).join("") +
    '<option value="">(no address: save the job without an email)</option>';
  if (!r.emails_found.length) sel.value = "";
  const ev = $("ev");
  ev.innerHTML = r.evidence ? "From the post: “" + esc(r.evidence) + "”" : ""; show(ev, !!r.evidence);
  const notes = [...r.notes];
  if (r.subject) notes.unshift("Subject line the post asks for: " + r.subject);
  if (r.posted_how) notes.push("Posted date read from " + r.posted_how);
  $("notes").innerHTML = notes.map(n => `<div class="note">${esc(n)}</div>`).join("");
  const dup = $("dup");
  if (r.duplicate) {
    dup.innerHTML = "Already applied: " + esc(r.duplicate.company) + " – " + esc(r.duplicate.role_title) +
      " (" + esc(r.duplicate.state === "submitted" ? "sent" : r.duplicate.state) + "). Saving won't create a second one.";
  }
  show(dup, !!r.duplicate);
  st.textContent = "Check the fields, then save."; show($("start"), false); show($("capform"), true);
};

$("cancel").onclick = () => window.close();

$("save").onclick = async () => {
  const b = $("save"); b.disabled = true; b.textContent = "Saving and drafting…";
  const body = {};
  for (const k of ["company", "role_title", "location", "posted", "apply_email"]) body[k] = $("f_" + k).value.trim();
  const r = await send({type: "capture_save", id: captureId, body});
  b.disabled = false; b.textContent = "Save and draft the email";
  if (!r.ok) { st.textContent = r.error; st.className = "bad"; return; }
  show($("capform"), false);
  const out = $("result"); show(out, true);
  if (r.duplicate) {
    st.textContent = "Not saved again: you already have this application."; st.className = "bad";
    out.innerHTML = `<p>${esc(r.duplicate.company)} – ${esc(r.duplicate.role_title)}: ${esc(r.duplicate.state)}.</p>`;
    return;
  }
  const j = r.job || {};
  let html = `<p><b>${esc(j.company)} – ${esc(j.role_title)}</b><br>fit ${esc(j.fit_score)} (${esc(j.fit_decision)}) · CV: ${esc(j.cv_label || "general")}</p>`;
  if (r.draft && r.draft.state === "draft") html += `<p class="ok">Email drafted in Gmail → Drafts, to ${esc(r.draft.to_address)}.<br>Subject: ${esc(r.draft.subject)}<br>Check it and press Send in Gmail.</p>`;
  else if (r.draft) html += `<p class="bad">Not drafted: ${esc(r.draft.hurdle_reason || r.draft.state)}</p>`;
  else if (r.draft_error) html += `<p class="bad">Saved, but the email wasn't drafted: ${esc(r.draft_error)}</p>`;
  else html += "<p>Saved as a job (no address in the post, so no email).</p>";
  out.innerHTML = html;
  st.textContent = "Saved."; st.className = "ok";
};

// ---------- Scan this page (8 Dec 2026) ----------
// Only when you click: the page you opened is read (scrolled first if ticked), and the posts that give an email
// address go to Jarbis, which saves and drafts them one by one. You can close this popup; the work carries on.
const ICON = {saved: "✓", duplicate: "=", needs_you: "?", seen: "·", not_hiring: "–", error: "!"};

scan.onclick = async () => {
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab || !/^https:\/\//.test(tab.url || "")) { st.textContent = "Open the page with the posts first."; st.className = "bad"; return; }
  const scrolls = $("scroll").checked ? 8 : 0;
  scan.disabled = true; scan.textContent = scrolls ? "Scrolling and reading the page…" : "Reading the page…"; st.className = "";
  let page;
  try {
    await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["content.js"]});
    const [r] = await chrome.scripting.executeScript({target: {tabId: tab.id}, args: [{scrolls, pause: 1500}],
      func: (o) => window.__jaScan ? window.__jaScan(o) : null});
    page = r && r.result;
  } catch (e) {
    st.textContent = "Chrome won't let extensions into this page (" + (e.message || e) + ")."; st.className = "bad";
    scan.disabled = false; scan.textContent = "Scan this page for hiring posts"; return;
  }
  scan.textContent = "Scan this page for hiring posts"; scan.disabled = false;
  if (!page) { st.textContent = "Couldn't read this page. Reload it and try again."; st.className = "bad"; return; }
  if (!page.posts.length) {
    st.textContent = `Read ${page.total} post(s): none gives an email address. Scroll further or try another search.`;
    return;
  }
  const r = await send({type: "scan", body: page});
  if (!r.ok) { st.textContent = r.error; st.className = "bad"; return; }
  show($("start"), false);
  const out = $("result"); show(out, true);
  st.textContent = `Read ${page.total} post(s); ${r.with_email} give an email address. Saving and drafting…`;
  const poll = async () => {
    const s = await send({type: "scan_status", id: r.scan_id});
    if (!s.ok) { st.textContent = s.error; st.className = "bad"; return; }
    out.innerHTML = `<p>${s.done} of ${s.with_email} done. You can close this; results stay on Jarbis → LNI.</p>` +
      '<ul class="res">' + s.results.map(x => `<li>${ICON[x.status] || ""} ` +
        (x.company || x.role ? `<b>${esc(x.company)} – ${esc(x.role)}</b> ` : "") + esc(x.label) +
        (x.drafted ? ` · drafted to ${esc(x.address)}` : (x.draft_error ? ` · ${esc(x.draft_error)}` : "")) + "</li>").join("") + "</ul>";
    if (s.status === "running") return setTimeout(poll, 2000);
    st.textContent = s.text || "Done."; st.className = s.status === "done" ? "ok" : "bad";
  };
  poll();
};
