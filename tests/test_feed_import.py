"""
End-to-end check of the dashboard's Feed Import page, run headlessly with
Streamlit's AppTest against a throwaway copy of the DB and a local HTTP server
serving a generated feed. Never touches the real jobs.db.

    python tests/test_feed_import.py
"""
import functools
import http.server
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[bool, str]] = []


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


def main():
    print("=" * 62)
    print("Feed Import page (AppTest)")
    print("=" * 62)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="feedimport_"))
    db = tmp / "jobs.db"

    import tracker
    import h1b_lookup
    import resume_matcher
    # Deterministic regardless of environment: if sentence-transformers is
    # installed, the Browse page would otherwise load torch + the model on the
    # first render (tens of seconds) and this test would be measuring that.
    resume_matcher.USE_SEMANTIC = False
    tracker.DB_PATH = db
    tracker._DB_INITIALIZED = False
    h1b_lookup.DB_PATH = db
    tracker.init_db()

    # A job already in the tracker at "interview" must never be pulled back to "applied".
    tracker.upsert_jobs([{"id": "feedjob1", "company": "Acme", "title": "Backend Engineer",
                          "location": "Remote", "apply_url": "https://jobs.lever.co/acme/1",
                          "posted_at": datetime.now(timezone.utc).isoformat(), "source": "lever"}],
                        notify=False)
    tracker.set_status("feedjob1", "interview")

    import build_feed as bf
    cfg = bf.load_config(bf.DEFAULT_CONFIG)
    now = bf.now_et()
    today = now.date().isoformat()
    recs = []
    for i in range(1, 5):
        job = {"id": f"feedjob{i}", "title": f"Software Engineer {i}", "company": "Acme" if i == 1 else f"Co{i}",
               "location": "Remote - US", "work_type": "Remote",
               "posted_at": datetime.now(timezone.utc) - timedelta(hours=i),
               "apply_url": f"https://jobs.lever.co/co/{i}", "description_snippet": "Build APIs.",
               "source": "lever"}
        recs.append(bf.to_record({"job": job, "url": job["apply_url"], "ease": "easy",
                                  "resume": "r.pdf", "score": 0.7, "skills": []}, {}, now.isoformat()))
    feed = tmp / "feed"
    bf.write_outputs(feed, today=today, today_jobs=recs, batch=recs, now=now, cfg=cfg,
                     seen={"ids": {}, "keys": {}}, h1b={})
    check("archive day JSON written", (feed / "archive" / f"{today}.json").exists(), True)
    check("archive index JSON written", (feed / "archive" / "index.json").exists(), True)

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(feed))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["FEED_URL"] = f"http://127.0.0.1:{srv.server_address[1]}/"
    os.environ.pop("APP_PASSWORD", None)

    try:
        from streamlit.testing.v1 import AppTest
        at = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=60)
        at.run()
        at.sidebar.radio[0].set_value("📥 Feed Import").run()
        check("page renders without exceptions", len(at.exception), 0)
        titles = [m.value for m in at.metric]
        check("shows 4 jobs in feed", titles[0] if titles else None, "4")
        check("1 already past saved (the interview)", titles[1] if len(titles) > 1 else None, "1")

        at.checkbox(key=f"feed_import_all_{today}").check().run()
        btn = next(b for b in at.button if "Mark ticked as applied" in b.label)
        btn.click().run()
        check("no exceptions after marking", len(at.exception), 0)

        con = sqlite3.connect(db)
        status = dict(con.execute("SELECT id, status FROM applications WHERE id LIKE 'feedjob%'"))
        con.close()
        check("all 4 feed jobs now in the tracker", len(status), 4)
        check("new jobs marked applied", [status.get(f"feedjob{i}") for i in (2, 3, 4)], ["applied"] * 3)
        check("interview NOT downgraded to applied", status.get("feedjob1"), "interview")
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
