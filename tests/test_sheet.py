"""
Offline checks for the Google Sheet sink — sheet_sink.py and build_feed.py --sink sheet —
against a local mock of the Apps Script web app. No network, no real fetch.

    python tests/test_sheet.py
"""
import io
import os
import pathlib
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import aggregator  # noqa: E402
import build_feed as bf  # noqa: E402
import resume_matcher  # noqa: E402
import sheet_sink  # noqa: E402
from sheet_mock import COLUMNS, MockSheet  # noqa: E402

RESULTS: list[tuple[bool, str]] = []
TODAY = bf.now_et().date().isoformat()


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


def fake_job(i, company=None, title=None, **kw):
    j = {"id": f"job{i}", "title": title or f"Software Engineer {i}", "company": company or f"Co{i}",
         "location": "Remote - US", "work_type": "Remote", "experience_level": "Mid",
         "posted_at": datetime.now(timezone.utc) - timedelta(hours=i),
         "apply_url": f"https://jobs.lever.co/co{i}/{i}", "description_snippet": "Build APIs.",
         "source": "lever", "is_vendor": 0}
    j.update(kw)
    return j


JOBS: list[dict] = []
HEALTHY = {"raw_total": 20000, "raw_counts": {"greenhouse": 12000}, "filtered": 0, "deduped": 0}


def stub_pipeline():
    aggregator.aggregate = lambda **kw: (list(JOBS), dict(HEALTHY))
    resume_matcher.load_resumes = lambda: {"Nandu Backend Developer.pdf": "python backend"}
    resume_matcher.match_resumes = lambda job, resumes: [("Nandu Backend Developer.pdf", 0.7,
                                                          {"matched_skills": ["python"]})]


def write_config(tmp: pathlib.Path, cap: int = 60, name: str = "cfg.toml") -> str:
    text = (ROOT / "feed_config.toml").read_text(encoding="utf-8").replace("h1b = true", "h1b = false")
    assert "daily_cap = 0" in text, "shipped config should be unlimited"
    text = text.replace("daily_cap = 0", f"daily_cap = {cap}")
    p = tmp / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def run(argv, sheet: MockSheet | None, secret=None) -> tuple[int, str]:
    env_before = {k: os.environ.get(k) for k in ("SHEET_WEBHOOK_URL", "SHEET_SECRET", "GITHUB_OUTPUT")}
    if sheet:
        os.environ["SHEET_WEBHOOK_URL"] = sheet.url
        os.environ["SHEET_SECRET"] = secret or sheet.secret
    else:
        os.environ.pop("SHEET_WEBHOOK_URL", None)
        os.environ.pop("SHEET_SECRET", None)
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = bf.main(argv)
    finally:
        for k, v in env_before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return rc, buf.getvalue()


def test_rows():
    print("\n── to_sheet_row ──")
    rec = {"id": "abc", "title": "=HYPERLINK(\"http://evil\",\"x\")", "company": "+Acme", "use_resume": "Backend",
           "match": 0.763, "apply_ease": "easy", "h1b": "heavy", "location": "Remote - US",
           "posted_at": "2026-12-01T10:00:00+00:00", "apply_url": "https://jobs.lever.co/a/1"}
    row = sheet_sink.to_sheet_row(rec, f"{TODAY} 07:23")
    check("13 columns, matching the Apps Script headers", (len(row), sheet_sink.COLUMNS), (13, COLUMNS))
    check("formula in title neutralized", row[2].startswith("'="), True)
    check("leading + in company neutralized", row[3], "'+Acme")
    check("status and notes start blank", (row[0], row[11]), ("", ""))
    check("match as percent", row[5], "76%")
    check("friendly labels", (row[6], row[7]), ("Quick apply", "Frequent"))
    check("posted trimmed to date", row[9], "2026-12-01")
    check("job id last", row[12], "abc")


def test_sink_errors():
    print("\n── sheet_sink errors ──")
    s = MockSheet()
    try:
        check("state works through the 302 redirect", sheet_sink.fetch_state(s.url, s.secret), [])
        try:
            sheet_sink.fetch_state(s.url, "wrong")
            check("wrong secret raises", False, True)
        except sheet_sink.SheetError as e:
            check("wrong secret raises", "unauthorized" in str(e), True)
    finally:
        s.close()
    h = MockSheet(html_instead=True)
    try:
        sheet_sink.fetch_state(h.url, h.secret)
        check("HTML (wrong access setting) raises", False, True)
    except sheet_sink.SheetError as e:
        check("HTML (wrong access setting) raises with a hint", "Anyone" in str(e), True)
    finally:
        h.close()
    try:
        sheet_sink.fetch_state("http://127.0.0.1:1/exec", "x")
        check("unreachable raises", False, True)
    except sheet_sink.SheetError:
        check("unreachable raises", True, True)


def test_build_runs():
    print("\n── build_feed --sink sheet ──")
    stub_pipeline()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="sheetsink_"))
    cfg = write_config(tmp)
    state = str(tmp / "state")
    JOBS[:] = [fake_job(i) for i in range(1, 9)]
    s = MockSheet()
    try:
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s)
        check("first run exits 0", rc, 0)
        check("first run appends all 8", len(s.rows), 8)
        check("rows stamped with today's date", all(r[10].startswith(TODAY) for r in s.rows), True)
        check("resume label, never filename", {r[4] for r in s.rows}, {"Backend"})
        check("log reports the append", "Appended 8 rows" in out, True)

        JOBS.append(fake_job(99, company="Co1 Inc.", title="Software Engineer 1"))  # same job, other source
        JOBS.append(fake_job(10))
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s)
        check("second run: no repeats, only the 1 genuinely new job", len(s.rows), 9)
        check("dedup by normalized company|title (Co1 Inc. == Co1)", sum(r[3] == "Co1 Inc." for r in s.rows), 0)

        before = len(s.rows)
        JOBS.append(fake_job(11))
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state, "--dry-run"], s)
        check("dry run appends nothing", len(s.rows), before)
        check("dry run prints the would-be row", "job11" in out and "[dry-run]" in out, True)

        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s, secret="wrong")
        check("bad secret: exit 2, nothing appended", (rc, len(s.rows)), (2, before))

        rc, out = run(["--sink", "sheet", "--config", cfg], None)
        check("missing env: exit 2", rc, 2)
    finally:
        s.close()

    print("\n── daily budget ──")
    s = MockSheet()
    try:
        for i in range(58):
            s.add_row(id=f"old{i}", company=f"Old{i}", title="Engineer", added=f"{TODAY} 01:23")
        s.add_row(id="yday", company="Y", title="Engineer", added="2000-01-01 09:00")
        JOBS[:] = [fake_job(i) for i in range(100, 110)]
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s)
        check("only the 2 left in today's budget are appended", len(s.rows) - 59, 2)

        gh = tmp / "gh_output.txt"
        os.environ["GITHUB_OUTPUT"] = str(gh)
        rc, out = run(["--sink", "sheet", "--config", cfg, "--check-budget"], s)
        check("--check-budget says skip once 60 today", gh.read_text().strip().splitlines()[-1], "skip=true")
        empty = MockSheet()
        try:
            rc, out = run(["--sink", "sheet", "--config", cfg, "--check-budget"], empty)
            check("--check-budget on an empty sheet says go", gh.read_text().strip().splitlines()[-1], "skip=false")
        finally:
            empty.close()
        os.environ.pop("GITHUB_OUTPUT", None)

        n = len(s.rows)
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s)
        check("full day: exits 0 without appending", (rc, len(s.rows)), (0, n))
    finally:
        s.close()

    print("\n── unlimited mode (shipped config: daily_cap = 0) ──")
    shipped = write_config(tmp, cap=0, name="cfg_unlimited.toml")
    s = MockSheet()
    try:
        for i in range(80):
            s.add_row(id=f"old{i}", company=f"Old{i}", title="Engineer", added=f"{TODAY} 01:23")
        JOBS[:] = [fake_job(i) for i in range(200, 300)]  # 100 distinct-company jobs
        check("budget is unlimited when cap is 0", bf.remaining_budget(5000, 0), bf.UNLIMITED)
        rc, out = run(["--sink", "sheet", "--config", shipped, "--state-dir", state], s)
        check("past 60 already today: still appends all 100 new jobs", (rc, len(s.rows) - 80), (0, 100))
        check("log says 'N today', not N/cap", "180 today" in out, True)

        JOBS.extend(fake_job(i) for i in range(300, 305))
        rc, out = run(["--sink", "sheet", "--config", shipped, "--state-dir", state], s)
        check("next hourly run adds only the 5 new ones, no repeats", len(s.rows) - 180, 5)
        check("still no duplicate Job IDs", len({r[12] for r in s.rows}), len(s.rows))

        rc, out = run(["--sink", "sheet", "--config", shipped, "--state-dir", state], s)
        check("a run with nothing new appends nothing and succeeds", (rc, len(s.rows) - 185), (0, 0))

        gh = tmp / "gh_output2.txt"
        os.environ["GITHUB_OUTPUT"] = str(gh)
        rc, out = run(["--sink", "sheet", "--config", shipped, "--check-budget"], s)
        check("--check-budget never skips when unlimited", gh.read_text().strip().splitlines()[-1], "skip=false")
        os.environ.pop("GITHUB_OUTPUT", None)

        many = [fake_job(i, company="SameCo", title=f"Role {i}") for i in range(400, 425)]
        JOBS[:] = many
        before = len(s.rows)
        rc, out = run(["--sink", "sheet", "--config", shipped, "--state-dir", state], s)
        check("per-company cap (10/day) still applies with no daily cap", len(s.rows) - before, 10)
    finally:
        s.close()

    print("\n── partial runs (--sources) ──")
    seen_sources = []

    def spy_aggregate(**kw):
        seen_sources.append(kw.get("sources"))
        return list(JOBS), dict(HEALTHY, raw_counts={"greenhouse": 0, "workday": 8000, "lever": 0})
    aggregator.aggregate = spy_aggregate
    s = MockSheet()
    try:
        JOBS[:] = [fake_job(i) for i in range(500, 503)]
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state, "--sources", "workday"], s)
        check("--sources workday passes {'workday'} to the fetch", seen_sources[-1], {"workday"})
        check("partial run: a 20k-raw-total threshold doesn't apply, rows added", (rc, len(s.rows)), (0, 3))
        check("partial run: no warnings about the sources it didn't fetch", "returned 0 jobs" in out, False)

        aggregator.aggregate = lambda **kw: (list(JOBS), dict(HEALTHY, raw_counts={"workday": 0, "greenhouse": 9000}))
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state, "--sources", "workday"], s)
        check("partial run fails loudly if the requested source returns 0", (rc, len(s.rows)), (2, 3))

        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state, "--sources", "nosuchsource"], s)
        check("unknown source name: exit 2", rc, 2)
    finally:
        s.close()
        aggregator.aggregate = lambda **kw: (list(JOBS), dict(HEALTHY))

    print("\n── fetch_all_sources(sources=...) ──")
    import fetcher
    import staffing_sources
    called = []
    real_staffing = staffing_sources.fetch_staffing
    staffing_sources.fetch_staffing = lambda days=5, **kw: called.append("staffing") or []
    real = {n: getattr(fetcher, n) for n in ("fetch_greenhouse", "fetch_workday", "fetch_amazon", "fetch_himalayas")}
    fetcher.fetch_greenhouse = lambda slug: called.append("greenhouse") or []
    fetcher.fetch_workday = lambda t: called.append("workday") or []
    fetcher.fetch_amazon = lambda: called.append("amazon") or []
    fetcher.fetch_himalayas = lambda days=5: called.append("himalayas") or []
    for n in ("fetch_lever", "fetch_ashby", "fetch_workable", "fetch_smartrecruiters", "fetch_remoteok", "fetch_adzuna",
              "fetch_weworkremotely", "fetch_themuse", "fetch_usajobs", "fetch_arbeitnow", "fetch_jobicy",
              "fetch_remotive"):
        real[n] = getattr(fetcher, n)
        setattr(fetcher, n, lambda *a, _n=n, **k: called.append(_n) or [])
    try:
        fetcher.fetch_all_sources(sources={"workday"})
        check("only workday tasks ran", set(called), {"workday"})
        check("one task per configured tenant", len(called), len(fetcher.WORKDAY_COMPANIES))
        called.clear()
        fetcher.STATE_DIR = None    # earlier build_feed.main() calls in this process set it
        fetcher.fetch_all_sources()
        check("no state dir (dashboard): the slow staffing reader is skipped",
              ({"greenhouse", "amazon", "workday"} <= set(called), "staffing" in called), (True, False))
        called.clear()
        fetcher.STATE_DIR = "unused-by-stub"
        fetcher.fetch_all_sources()
        check("with a state dir (feed run): staffing runs too",
              {"greenhouse", "amazon", "workday", "staffing"} <= set(called), True)
        fetcher.STATE_DIR = None
        called.clear()
        fetcher.fetch_all_sources(sources={"staffing"})
        check("asked for by name: staffing runs even without a state dir", called, ["staffing"])
    finally:
        fetcher.STATE_DIR = None
        staffing_sources.fetch_staffing = real_staffing
        for n, f in real.items():
            setattr(fetcher, n, f)

    print("\n── .env loading ──")
    keep = os.environ.pop("SHEET_WEBHOOK_URL", None)
    try:
        envfile = tmp / "dot.env"
        envfile.write_text('# c\nSHEET_WEBHOOK_URL="http://x/exec"\nOTHER=1\n', encoding="utf-8")
        os.environ["OTHER"] = "kept"
        bf._load_dotenv(envfile)
        check("loads quoted values", os.environ.get("SHEET_WEBHOOK_URL"), "http://x/exec")
        check("existing environment wins", os.environ.get("OTHER"), "kept")
        check("main() itself never reads .env (tests must not touch the real sheet)",
              "SHEET_WEBHOOK_URL" in bf.main.__code__.co_names and "_load_dotenv" in bf.main.__code__.co_names, False)
    finally:
        os.environ.pop("SHEET_WEBHOOK_URL", None)
        os.environ.pop("OTHER", None)
        if keep is not None:
            os.environ["SHEET_WEBHOOK_URL"] = keep

    print("\n── health gate ──")
    s = MockSheet()
    try:
        HEALTHY_SAVED = dict(HEALTHY)
        HEALTHY.update({"raw_total": 300})
        rc, out = run(["--sink", "sheet", "--config", cfg, "--state-dir", state], s)
        check("thin fetch: exit 2, sheet untouched", (rc, s.append_calls), (2, 0))
        HEALTHY.clear()
        HEALTHY.update(HEALTHY_SAVED)
    finally:
        s.close()


def main():
    print("=" * 62)
    print("Sheet sink suite")
    print("=" * 62)
    test_rows()
    test_sink_errors()
    test_build_runs()
    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
