"""Checks a fresh Windows install of Jarbis (run by .github/workflows/windows-check.yml, in the installed folder).
Uses a made-up person; calls no AI."""
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

PORT = int(os.environ.get("JARBIS_PORT", "8000"))
BASE = f"http://127.0.0.1:{PORT}"
fails = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        fails.append(name)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def get(path, follow=True):
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
    try:
        r = opener.open(BASE + path, timeout=20)
        return r.status, r.read().decode("utf-8", "replace"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), e.headers
    except (urllib.error.URLError, ConnectionError, OSError):
        return 0, "", {}                       # not answering (e.g. while it restarts)


sys.path.insert(0, ".")
check("time zones", ZoneInfo("Asia/Kolkata") is not None)
s, body, _ = get("/healthz")
check("running", s == 200, body[:100])
s, _, h = get("/", follow=False)
check("new install opens Setup", s == 303 and h.get("location", "").startswith("/setup"), f"{s} {h.get('location')}")
s, body, _ = get("/setup")
check("Setup page", s == 200 and "1. Your AI" in body and "6. Connect Gmail" in body, str(s))
for page in ("/settings", "/by-hand", "/jobs", "/applications"):
    s, body, _ = get(page, follow=False)
    check(f"page {page}", s in (200, 303) and "Traceback" not in body, str(s))

from app.config import load_config                      # noqa: E402
from app import onboard as O, scheduler                # noqa: E402

cfg = load_config()
conn = sqlite3.connect(cfg.db_path)
conn.row_factory = sqlite3.Row
with scheduler._lock(cfg) as first:
    with scheduler._lock(cfg) as second:
        check("run lock (Windows)", first is True and second is False)

draft = {"name": "Test Person", "email": "test.person@example.com", "phone": "+91 90000 00001",
         "city": "Pune, Maharashtra", "headlines": ["Finance graduate"], "summaries": ["Finance and sales."],
         "education": [{"title": "MBA (Finance)", "org": "Example School of Business", "dates": "2023 - 2025"}],
         "experience": [{"title": "Sales Officer", "org": "Example Foods", "dates": "Jun 2021 - May 2023",
                         "kind": "full-time", "bullets": ["Managed 14 distributors, growing sales 18% in a year"]}],
         "projects": [], "skills": [{"group": "Tools", "lines": ["Excel · SQL"]}], "certifications": [],
         "languages": ["English · Hindi"]}
cv_text = "\n".join([draft["name"], draft["email"], draft["phone"], draft["city"], draft["headlines"][0],
                     draft["summaries"][0], "MBA (Finance)", "Example School of Business", "2023 - 2025",
                     "Sales Officer", "Example Foods", "Jun 2021 - May 2023", draft["experience"][0]["bullets"][0],
                     "Tools", "Excel · SQL", "English · Hindi"])
O._write(cfg, "draft.json", {"cv_text": cv_text, "draft": draft})
rows = O.fact_rows(draft, cv_text)
check("lines found in the CV", all(r["found"] for r in rows), str([r["value"] for r in rows if not r["found"]]))
O.confirm(cfg, conn, {r["key"]: r["value"] for r in rows})
O.save_details(cfg, conn, {"first_name": "Test", "last_name": "Person", "dob": "01/02/2000", "gender": "Female",
                           "nationality": "Indian", "city": "Pune, Maharashtra", "city_short": "Pune",
                           "degree": "MBA", "specialisation": "Finance", "institute": "Example School of Business",
                           "institute_short": "ESB", "edu_end": "April 2025", "currently_employed": "No",
                           "experience_months": "24", "notice": "Immediate joiner", "notice_days": "0",
                           "expected_ctc": "9", "cities": "Pune, Mumbai", "relocate": "Yes",
                           "families": ["sales_bd", "strategy"]})
out = O.write_profile(cfg, conn)
check("profile written", len(out["files"]) == 7, str(out["files"]))
cfg2 = load_config()
check("person", cfg2.person.name == "Test Person" and cfg2.person.pronouns == "she")
from app.emails import compose, load_email_rules       # noqa: E402
comp = compose({"id": 1, "company": "Acme", "role_title": "Area Sales Manager", "role_family": "sales_bd",
                "apply_email": "hr@acme.example", "jd_text": "Manage distributors. Email hr@acme.example"},
               load_email_rules(cfg2))
check("email draft", comp.subject == "Application: Area Sales Manager, Acme – Test Person" and "14 distributors" in comp.body)
s, body, _ = get("/")
check("Today page after setup", s == 200 and "Traceback" not in body, str(s))

# a restart into an update, the way the Update button does it
before = (Path("data/logs/restarts.log").read_text() if Path("data/logs/restarts.log").exists() else "")
Path("data/restart-requested").touch()
ok = False
for _ in range(60):
    time.sleep(3)
    after = Path("data/logs/restarts.log").read_text() if Path("data/logs/restarts.log").exists() else ""
    if after != before and get("/healthz")[0] == 200:
        ok = True
        break
check("restarts into an update", ok)
print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {', '.join(fails)}"))
sys.exit(1 if fails else 0)
