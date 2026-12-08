// Job Assistant filler: the only part that talks to the dashboard on this Mac (127.0.0.1:8000).
const BASE = "http://127.0.0.1:8000";
const H = {"X-Job-Assistant": "1"};

async function call(path, body) {
  const r = await fetch(BASE + path, body === undefined ? {headers: H}
    : {method: "POST", headers: {...H, "Content-Type": "application/json"}, body: JSON.stringify(body)});
  if (!r.ok) {
    let msg = "The dashboard answered " + r.status;
    try { const j = await r.json(); msg = j.error || j.detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}

async function cv(appId) {
  const r = await fetch(BASE + "/api/ext/cv/" + appId, {headers: H});
  if (!r.ok) throw new Error("No CV (" + r.status + ")");
  const buf = new Uint8Array(await r.arrayBuffer());
  let s = "";
  for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  const name = (r.headers.get("content-disposition") || "").match(/filename="?([^";]+)/);
  return {b64: btoa(s), name: name ? name[1] : "CV.pdf"};
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    try {
      if (msg.type === "ping") return reply({ok: true, ...(await call("/api/ext/ping"))});
      if (msg.type === "answers") return reply({ok: true, ...(await call("/api/ext/answers", msg.body))});
      if (msg.type === "cv") return reply({ok: true, ...(await cv(msg.appId))});
      if (msg.type === "confirmed") return reply({ok: true, ...(await call("/api/ext/confirmed", msg.body))});
      if (msg.type === "error") return reply({ok: true, ...(await call("/api/ext/error", msg.body))});
      // "Capture this post" (30 Nov 2026): the selected post, sent only when you click
      if (msg.type === "capture") return reply({ok: true, ...(await call("/api/ext/capture", msg.body))});
      if (msg.type === "capture_save")
        return reply({ok: true, ...(await call("/api/ext/capture/" + Number(msg.id) + "/save", msg.body))});
      // "Scan this page" (8 Dec 2026): posts with an email on the page you opened, sent when you click
      if (msg.type === "scan") return reply({ok: true, ...(await call("/api/ext/scan", msg.body))});
      if (msg.type === "scan_status") return reply({ok: true, ...(await call("/api/ext/scan/" + Number(msg.id)))});
      reply({ok: false, error: "unknown message"});
    } catch (e) {
      reply({ok: false, error: String(e && e.message || e).includes("Failed to fetch")
        ? "Jarbis isn't running on this Mac (start it, then try again)." : String(e.message || e)});
    }
  })();
  return true;
});
