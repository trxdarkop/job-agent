"""
End-to-end check of the dashboard's Feed Import page, run headlessly with
Streamlit's AppTest against a throwaway DB and a local mock of the Job Queue
sheet's web app. Never touches the real jobs.db.

    python tests/test_feed_import.py
"""
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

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
    from sheet_mock import MockSheet
    today = bf.now_et().date().isoformat()
    sheet = MockSheet()
    # feedjob1: already "interview" locally. feedjob2: Muse marked it Applied in the sheet.
    for i in range(1, 5):
        sheet.add_row(id=f"feedjob{i}", title=f"Software Engineer {i}", company="Acme" if i == 1 else f"Co{i}",
                      apply_url=f"https://jobs.lever.co/co/{i}", location="Remote - US", match="70%",
                      use_resume="Backend", added=f"{today} 07:23", posted=today,
                      status="Applied" if i == 2 else "")
    sheet.add_row(id="olderjob", title="Old Engineer", company="OldCo", apply_url="https://jobs.lever.co/o/1",
                  added="2000-01-01 07:23")
    os.environ["SHEET_WEBHOOK_URL"] = sheet.url
    os.environ["SHEET_SECRET"] = sheet.secret
    os.environ.pop("APP_PASSWORD", None)

    try:
        from streamlit.testing.v1 import AppTest
        at = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=60)
        at.run()
        at.sidebar.radio[0].set_value("📥 Feed Import").run()
        check("page renders without exceptions", len(at.exception), 0)
        check("days come from the sheet, newest first", at.selectbox(key="feed_import_day").value, today)
        metrics = [m.value for m in at.metric]
        check("4 jobs that day (older day excluded)", metrics[0] if metrics else None, "4")
        check("1 marked Applied by Muse", metrics[1] if len(metrics) > 1 else None, "1")
        check("1 already past saved (the interview)", metrics[2] if len(metrics) > 2 else None, "1")

        btn = next(b for b in at.button if "Mark ticked as applied" in b.label)
        btn.click().run()
        con = sqlite3.connect(db)
        status = dict(con.execute("SELECT id, status FROM applications WHERE id LIKE 'feedjob%'"))
        con.close()
        check("Muse's Applied row imported as applied without ticking", status.get("feedjob2"), "applied")
        check("unticked rows not imported", "feedjob3" in status, False)

        at.checkbox(key=f"feed_import_all_{today}").check().run()
        btn = next(b for b in at.button if "Mark ticked as applied" in b.label)
        btn.click().run()
        check("no exceptions after marking", len(at.exception), 0)

        con = sqlite3.connect(db)
        status = dict(con.execute("SELECT id, status FROM applications WHERE id LIKE 'feedjob%'"))
        con.close()
        check("all 4 jobs now in the tracker", len(status), 4)
        check("new jobs marked applied", [status.get(f"feedjob{i}") for i in (2, 3, 4)], ["applied"] * 3)
        check("interview NOT downgraded to applied", status.get("feedjob1"), "interview")
    finally:
        sheet.close()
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
