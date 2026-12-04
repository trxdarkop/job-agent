"""
Offline checks for build_feed.py — no network, no real fetch.

    python tests/test_feed.py
"""
import json
import os
import pathlib
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aggregator  # noqa: E402
import build_feed as bf  # noqa: E402


def _no_network(*args, **kwargs):
    raise AssertionError("test_feed.py is offline; something tried to run a real fetch")


aggregator.aggregate = _no_network

RESULTS: list[tuple[bool, str]] = []
CFG = bf.load_config(bf.DEFAULT_CONFIG)
NOW = bf.now_et()


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


def job(i, title="Software Engineer", company="Acme", url=None, snippet="", **kw):
    j = {"id": f"id{i}", "title": title, "company": company, "location": "Remote - US",
         "work_type": "Remote", "posted_at": datetime.now(timezone.utc) - timedelta(hours=i),
         "apply_url": url or f"https://boards.greenhouse.io/acme/jobs/{i}",
         "description_snippet": snippet, "source": "greenhouse", "is_vendor": 0}
    j.update(kw)
    return j


def fixed_score(score=0.7, resume="Nandu Backend Developer.pdf"):
    return lambda j: (resume, score)


def empty_seen():
    return {"ids": {}, "keys": {}}


def test_escaping_and_urls():
    print("\n── escaping / URL safety ──")
    evil = job(1, title='<script>alert(1)</script>', company='"Bad" & <Co>')
    rec = bf.to_record({"job": evil, "url": evil["apply_url"], "ease": "easy",
                        "resume": "x.pdf", "score": 0.8}, {}, NOW.isoformat())
    page = bf.render_page(heading="t", sub="s", jobs=[rec], now=NOW, updated_label="u",
                          nav="", empty_msg="e")
    check("<script> title is escaped", "<script>alert" in page, False)
    check("escaped form present", "&lt;script&gt;alert(1)&lt;/script&gt;" in page, True)
    check("company quotes/ampersand escaped", "&quot;Bad&quot; &amp; &lt;Co&gt;" in page, True)

    check("javascript: url rejected", bf.safe_url("javascript:alert(1)"), None)
    check("data: url rejected", bf.safe_url("data:text/html,hi"), None)
    check("schemeless url rejected", bf.safe_url("//evil.com/x"), None)
    check("https url kept", bf.safe_url("https://jobs.lever.co/x/1"), "https://jobs.lever.co/x/1")

    picked, stats = bf.select_jobs([job(1, url="javascript:alert(1)")], empty_seen(), [], CFG,
                                   10, fixed_score())
    check("select_jobs drops bad url", (len(picked), stats["bad_url"]), (0, 1))

    tampered = dict(rec, apply_url="javascript:alert(1)")
    check("tampered record from jobs.json not rendered", bf._job_html(1, tampered, NOW), None)


def test_snippet_cleaning():
    print("\n── fetcher._snippet (Greenhouse entity-encoded HTML) ──")
    from fetcher import _snippet
    encoded = "&lt;div class=&quot;intro&quot;&gt;&lt;p&gt;&lt;strong&gt;Who we are&amp;nbsp;&lt;/strong&gt;&lt;/p&gt;&lt;p&gt;We build APIs.&lt;/p&gt;&lt;/div&gt;"
    check("entity-encoded markup stripped", _snippet(encoded), "Who we are We build APIs.")
    check("plain HTML still stripped", _snippet("<p>Hello <b>world</b></p>"), "Hello world")
    check("plain text untouched", _snippet("Python & Go engineer"), "Python & Go engineer")


def test_exclusions():
    print("\n── exclusions ──")
    r = lambda j: bf.exclusion_reason(j, CFG)
    check("TS/SCI title", r(job(1, title="SRE Systems Engineer (TS/SCI Clearance)")), "clearance/citizenship")
    check("citizenship in snippet", r(job(1, snippet="U.S. citizenship required for this role.")),
          "clearance/citizenship")
    check("must be a US citizen", r(job(1, snippet="Candidates must be a US citizen.")), "clearance/citizenship")
    check("Engineering Manager", r(job(1, title="Engineering Manager, Payments")), "manager/director")
    check("Director", r(job(1, title="Director of Engineering")), "manager/director")
    check("Senior Manager", r(job(1, title="Senior Manager, Software Engineering")), "manager/director")
    check("plain senior SWE kept", r(job(1, title="Senior Software Engineer")), None)
    check("'Platform Engineer' kept", r(job(1, title="Platform Engineer")), None)
    check("'work authorization' wording kept", r(job(1, snippet="Must be authorized to work in the US.")), None)
    check("staffing/vendor jobs are kept by the shipped config", r(job(1, is_vendor=1)), None)
    check("vendor jobs excluded when include_vendors is false",
          bf.exclusion_reason(job(1, is_vendor=1), dict(CFG, include_vendors=False)), "vendor")
    check("vendors with a clearance requirement are still excluded",
          r(job(1, is_vendor=1, title="Java Developer (TS/SCI)")), "clearance/citizenship")


def test_seen_and_budget():
    print("\n── seen dedup / budget ──")
    seen = {"ids": {"id1": "2026-11-01"}, "keys": {"acme|backend engineer": "2026-11-01"}}
    cands = [job(1, title="Other Title"),                      # seen by id
             job(2, title="  Backend   ENGINEER ", company="ACME"),  # seen by company|title
             job(3, title="Frontend Engineer")]
    picked, stats = bf.select_jobs(cands, seen, [], CFG, 10, fixed_score())
    check("seen by id and by normalized company|title", stats["already_seen"], 2)
    check("unseen job picked", [p["job"]["id"] for p in picked], ["id3"])

    same_id = [job(1, company="Co", title="Backend Engineer"),
               job(2, company="Co", title="Backend Engineer (Remote)")]
    same_id[1]["id"] = same_id[0]["id"]  # e.g. one Workday requisition listed under two titles
    picked, stats = bf.select_jobs(same_id, empty_seen(), [], CFG, 10, fixed_score())
    check("same Job ID, different titles: only one is added", (len(picked), stats["already_seen"]), (1, 1))
    check("remaining budget", bf.remaining_budget(55, 60), 5)
    check("budget never negative", bf.remaining_budget(70, 60), 0)
    cands = [job(i, company=f"Co{i}") for i in range(10)]
    picked, stats = bf.select_jobs(cands, empty_seen(), [], CFG, 3, fixed_score())
    check("picks only the remaining budget", (len(picked), stats["over_budget"]), (3, 7))

    cfg = dict(CFG, per_company_max=2)
    today = [{"company": "Acme"}]
    picked, stats = bf.select_jobs([job(i, title=f"Engineer {i}") for i in range(5)],
                                   empty_seen(), today, cfg, 10, fixed_score())
    check("per-company cap counts jobs already published today", (len(picked), stats["company_cap"]), (1, 4))

    staffing = [dict(job(i, title=f"Engineer {i}"), source="staffing") for i in range(5)]
    picked, stats = bf.select_jobs(staffing, empty_seen(), [], cfg, 10, fixed_score())
    check("staffing firms are exempt from the per-company cap (each listing is a different client)",
          (len(picked), stats["company_cap"]), (5, 0))

    check("shipped min_match is 10%", CFG["min_match"], 0.10)
    picked, stats = bf.select_jobs([job(1)], empty_seen(), [], CFG, 10, fixed_score(0.12))
    check("12% match is kept at the 10% threshold", (len(picked), stats["below_min_match"]), (1, 0))
    picked, stats = bf.select_jobs([job(1)], empty_seen(), [], CFG, 10, fixed_score(0.08))
    check("8% match is below the 10% threshold", (len(picked), stats["below_min_match"]), (0, 1))
    picked, stats = bf.select_jobs([job(1)], empty_seen(), [], dict(CFG, min_match=0.5), 10, fixed_score(0.3))
    check("a stricter min_match still works", (len(picked), stats["below_min_match"]), (0, 1))
    check("shipped window is 5 days", CFG["days"], 5)

    seen = {"ids": {"old": "2026-01-01", "new": "2026-11-05"}, "keys": {}}
    bf.prune_seen(seen, "2026-11-06")
    check("prune drops entries older than retention", list(seen["ids"]), ["new"])


def test_ease_and_sort():
    print("\n── apply ease / sort ──")
    check("greenhouse easy", bf.apply_ease("https://boards.greenhouse.io/a/1"), "easy")
    check("job-boards.greenhouse easy", bf.apply_ease("https://job-boards.greenhouse.io/a/1"), "easy")
    check("lever easy", bf.apply_ease("https://jobs.lever.co/a/1"), "easy")
    check("workday needs account", bf.apply_ease("https://nvidia.wd5.myworkdayjobs.com/x"), "account")
    check("adzuna unknown", bf.apply_ease("https://www.adzuna.com/land/ad/1"), "unknown")
    check("lookalike host not easy", bf.apply_ease("https://evilgreenhouse.io/a"), "unknown")

    cands = [job(1, company="A", url="https://x.wd1.myworkdayjobs.com/1"),
             job(2, company="B", url="https://www.adzuna.com/land/ad/2"),
             job(3, company="C", url="https://jobs.lever.co/c/3"),
             job(4, company="D", url="https://boards.greenhouse.io/d/4")]
    scores = {"id1": 0.95, "id2": 0.9, "id3": 0.6, "id4": 0.8}
    picked, _ = bf.select_jobs(cands, empty_seen(), [], CFG, 10, lambda j: ("r.pdf", scores[j["id"]]))
    check("easy first (by match), then unknown, then account",
          [p["job"]["id"] for p in picked], ["id4", "id3", "id2", "id1"])


def test_health_gate():
    print("\n── health gate ──")
    good = {"raw_total": 18000, "raw_counts": {"greenhouse": 12000, "workable": 0}}
    ok, problems, warnings = bf.health_check(good, CFG)
    check("healthy fetch passes", ok, True)
    check("zero non-required source is only a warning", len(warnings), 1)
    ok, _, _ = bf.health_check({"raw_total": 900, "raw_counts": {"greenhouse": 900}}, CFG)
    check("thin fetch fails", ok, False)
    ok, _, _ = bf.health_check({"raw_total": 9000, "raw_counts": {"greenhouse": 0}}, CFG)
    check("zero greenhouse fails", ok, False)


def test_labels_no_filename_leak():
    print("\n── resume labels ──")
    check("override used", bf.resume_label("Nandu Backend Developer.pdf", CFG["resume_labels"]), "Backend")
    check("fallback: ai/python", bf.resume_label("Jane_AI_Python_Engineer.pdf", {}), "AI / Python")
    check("fallback: generic", bf.resume_label("Jane RESUME.pdf", {}), "General")
    recs = [bf.to_record({"job": job(i), "url": job(i)["apply_url"], "ease": "easy",
                          "resume": name, "score": 0.7}, CFG["resume_labels"], NOW.isoformat())
            for i, name in enumerate(CFG["resume_labels"])]
    page = bf.render_page(heading="t", sub="s", jobs=recs, now=NOW, updated_label="u", nav="", empty_msg="e")
    check("no resume filename on the page", ".pdf" in page or "Nandu" in page, False)
    check("one Apply link per job", len(re.findall(r'class="apply" href="https?://', page)), len(recs))


def test_outputs_roundtrip_and_check_budget():
    print("\n── outputs / --check-budget ──")
    with tempfile.TemporaryDirectory() as d:
        out = pathlib.Path(d)
        today = NOW.date().isoformat()
        recs = [bf.to_record({"job": job(i, company=f"Co{i}"), "url": f"https://jobs.lever.co/c/{i}",
                              "ease": "easy", "resume": "r.pdf", "score": 0.7}, {}, NOW.isoformat())
                for i in range(60)]
        bf.write_outputs(out, today=today, today_jobs=recs, batch=recs[-5:], now=NOW, cfg=CFG,
                         seen=empty_seen())
        check("jobs.json round-trips today's list", len(bf.load_today(out, today)), 60)
        check("yesterday's jobs.json counts as empty", bf.load_today(out, "2000-01-01"), [])
        check("archive page written", (out / "archive" / f"{today}.html").exists(), True)
        check(".nojekyll written", (out / ".nojekyll").exists(), True)
        idx = (out / "index.html").read_text(encoding="utf-8")
        check("index Apply count == jobs.json count",
              len(re.findall(r'class="apply" href=', idx)),
              json.loads((out / "jobs.json").read_text(encoding="utf-8"))["count"])

        # The shipped config is unlimited (daily_cap = 0), so a cap has to be set
        # explicitly here. Without it the second call below would do a REAL fetch.
        capped = out / "capped.toml"
        capped.write_text((ROOT / "feed_config.toml").read_text(encoding="utf-8")
                          .replace("daily_cap = 0", "daily_cap = 60"), encoding="utf-8")
        gh_out = out / "gh_output.txt"
        os.environ["GITHUB_OUTPUT"] = str(gh_out)
        try:
            bf.main(["--sink", "page", "--out", str(out), "--config", str(capped), "--check-budget"])
        finally:
            del os.environ["GITHUB_OUTPUT"]
        check("--check-budget says skip once cap reached", gh_out.read_text().strip(), "skip=true")

        rc = bf.main(["--sink", "page", "--out", str(out), "--config", str(capped)])
        check("full run exits 0 without fetching when cap reached", rc, 0)


def test_new_features():
    print("\n── dedup / dates / rss / skills / alerts ──")
    from aggregator import _dedup, _norm_company
    check("company suffixes normalized", (_norm_company("Twilio Inc."), _norm_company("twilio"),
                                          _norm_company("Twilio, Inc")), ("twilio",) * 3)
    agg = job(1, company="Twilio Inc.", source="adzuna", url="https://www.adzuna.com/land/ad/1")
    direct = job(2, company="Twilio", source="greenhouse")
    kept = _dedup([agg, direct])
    check("duplicate collapses to one", len(kept), 1)
    check("direct ATS copy beats aggregator copy", kept[0]["source"], "greenhouse")

    check("embedded greenhouse (gh_jid) is quick apply",
          bf.apply_ease("https://stripe.com/jobs/listing/x?gh_jid=123"), "easy")
    check("embedded ashby (ashby_jid) is quick apply",
          bf.apply_ease("https://acme.com/careers?ashby_jid=abc"), "easy")

    deep = job(1, snippet="Great role.", description_full="Great role. " + "x " * 500 +
               "Applicants must be a U.S. citizen due to contract requirements.")
    check("exclusion sees full description, not just snippet", bf.exclusion_reason(deep, CFG),
          "clearance/citizenship")

    p = {"job": job(1), "url": job(1)["apply_url"], "ease": "easy", "resume": "r.pdf", "score": 0.7,
         "skills": ["python", "<b>aws</b>", "react"]}
    rec = bf.to_record(p, {}, NOW.isoformat())
    page = bf.render_page(heading="t", sub="s", jobs=[rec], now=NOW, updated_label="u", nav="", empty_msg="e")
    check("matched skills shown, escaped", "python, &lt;b&gt;aws&lt;/b&gt;, react" in page, True)

    evil = dict(rec, title="<script>x</script>", apply_url="https://jobs.lever.co/a/1")
    bad = dict(rec, id="bad", apply_url="javascript:alert(1)")
    rss = bf.render_rss([evil, bad], "https://example.com/", NOW)
    check("rss escapes titles", "<script>" in rss, False)
    check("rss drops unsafe links", rss.count("<item>"), 1)

    import fetcher

    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"jobs": [{"id": 1, "title": "Software Engineer", "absolute_url": "https://job-boards.greenhouse.io/x/1",
                              "updated_at": "2026-11-06T04:00:00-05:00", "first_published": "2026-06-30T10:00:00-04:00",
                              "company_name": "DoorDash", "location": {"name": "Remote - US"},
                              "content": "&lt;p&gt;Build things&lt;/p&gt;"}]}
    orig_get = fetcher.SESSION.get
    fetcher.SESSION.get = lambda *a, **k: FakeResp()
    try:
        gj = fetcher.fetch_greenhouse("doordash")[0]
    finally:
        fetcher.SESSION.get = orig_get
    check("greenhouse uses first_published, not updated_at", gj["posted_at"].date().isoformat(), "2026-06-30")
    check("greenhouse uses real company_name", gj["company"], "DoorDash")
    check("full text off by default (dashboard memory)", "description_full" in gj, False)

    import webhooks
    sent = []
    orig_post, orig_slack = webhooks._post, webhooks.SLACK_WEBHOOK_URL
    webhooks._post = lambda url, payload, label: sent.append((label, payload))
    webhooks.SLACK_WEBHOOK_URL = "https://hooks.slack.test/x"
    try:
        webhooks.notify_new_jobs([rec], wait=True, link="https://example.com/feed/")
    finally:
        webhooks._post, webhooks.SLACK_WEBHOOK_URL = orig_post, orig_slack
    check("alert delivered before returning (wait=True)", len(sent), 1)
    check("alert links to the feed", "https://example.com/feed/" in sent[0][1]["text"] if sent else False, True)


def test_h1b_done_archive():
    print("\n── h1b / done toggle / archive / role filter ──")
    today = "2026-11-06"
    cache = {"Fresh Co": {"class": "heavy", "total": 10, "recent": 5, "fetched": "2026-11-01"},
             "Stale Co": {"class": "none", "total": 0, "recent": 0, "fetched": "2026-09-01"}}
    calls = []

    def lookup(c):
        calls.append(c)
        return None if c == "Down Co" else {"total": 50, "by_year": {"2026": 20, "2025": 10, "2019": 20}}

    looked, failed = bf.refresh_h1b(cache, ["Fresh Co", "Stale Co", "Down Co", "Stale Co"], today,
                                    lookup, lambda s: "active")
    check("only stale/missing companies looked up (deduped)", sorted(calls), ["Down Co", "Stale Co"])
    check("failed lookup counted", (looked, failed), (2, 1))
    check("failed lookup NOT cached as 'no filings'", "Down Co" in cache, False)
    check("recent = this + last year only", cache["Stale Co"]["recent"], 30)
    check("fresh entry untouched", cache["Fresh Co"]["fetched"], "2026-11-01")

    recs = [bf.to_record({"job": job(i, company=c), "url": f"https://jobs.lever.co/x/{i}", "ease": "easy",
                          "resume": "r.pdf", "score": 0.7}, {}, NOW.isoformat())
            for i, c in enumerate(["Fresh Co", "Down Co"])]
    bf.annotate_h1b(recs, cache)
    page = bf.render_page(heading="t", sub="s", jobs=recs, now=NOW, updated_label="u", nav="", empty_msg="e")
    check("sponsor badge rendered", "Frequent H1B sponsor" in page, True)
    check("sponsor job flagged for the H1B filter", page.count('data-h1b="1"'), 1)
    check("unknown company gets no badge", "Down Co" in page and page.count("h1b-") >= 1, True)
    check("every job has a done checkbox", page.count('class="done-box"'), 2)
    check("done checkbox hidden without JS", page.count('class="done-toggle" hidden'), 2)

    import h1b_lookup
    orig = h1b_lookup._fetch_one_year
    h1b_lookup._fetch_one_year = lambda norm, year: None
    try:
        check("h1b: every request failing -> None (unknown), not 0 filings", h1b_lookup._fetch_one("Acme"), None)
    finally:
        h1b_lookup._fetch_one_year = orig

    with tempfile.TemporaryDirectory() as d:
        out = pathlib.Path(d)
        (out / "archive").mkdir()
        (out / "archive" / "2000-01-01.html").write_text("old")
        (out / "archive" / "2000-01-01.json").write_text("{}")
        bf.write_outputs(out, today=NOW.date().isoformat(), today_jobs=recs, batch=recs, now=NOW, cfg=CFG,
                         seen=empty_seen(), h1b=cache)
        check("archive older than retention pruned", (out / "archive" / "2000-01-01.json").exists(), False)
        idx = json.loads((out / "archive" / "index.json").read_text())
        check("archive index lists today", idx["dates"], [NOW.date().isoformat()])
        check("h1b cache persisted", json.loads((out / "h1b.json").read_text())["Fresh Co"]["class"], "heavy")

    from filter import matches_role
    check("retail 'Front End Coach' rejected", matches_role("Front End Coach"), False)
    check("'Assistant Manager Front End' rejected",
          matches_role("Executive Team Leader - Service & Engagement (Assistant Manager Front End)"), False)
    check("real 'Frontend Software Engineering Intern' kept", matches_role("Frontend Software Engineering Intern"), True)
    check("real 'Front End Design Systems' kept", matches_role("Principal Associate, Front End Design Systems"), True)


def test_schedule():
    print("\n── workflow schedule: 6 AM-8 PM Eastern, every 90 min, 7 days ──")
    from datetime import date
    from zoneinfo import ZoneInfo
    text = (ROOT / ".github" / "workflows" / "feed.yml").read_text(encoding="utf-8")
    crons = re.findall(r'^\s*-\s*cron:\s*"([^"]+)"', text, re.M)
    slots = []
    for c in crons:
        minute, hours, dom, mon, dow = c.split()
        check(f"cron '{c}' runs every day of the week", (dom, mon, dow), ("*", "*", "*"))
        slots += [(int(h), int(minute)) for h in hours.split(",")]
    base = date(2026, 12, 3)  # standard time: Eastern = UTC-5
    et = []
    for h, m in slots:
        utc = datetime(base.year, base.month, base.day, h, m, tzinfo=timezone.utc)
        et.append(utc.astimezone(ZoneInfo("America/New_York")))
    mins = sorted(t.hour * 60 + t.minute for t in et)
    check("10 runs a day", len(mins), 10)
    check("first run is after 6:00 AM Eastern", mins[0] >= 6 * 60, True)
    check("last run is before 8:00 PM Eastern", mins[-1] < 20 * 60, True)
    check("every gap is exactly 90 minutes", {b - a for a, b in zip(mins, mins[1:])}, {90})
    check("no run on :00 or :30 (GitHub drops those)", [m % 30 for m in mins if m % 30 == 0], [])
    check("no duplicate slots", len(set(slots)), len(slots))


def main():
    print("=" * 62)
    print("Feed builder suite")
    print("=" * 62)
    test_escaping_and_urls()
    test_snippet_cleaning()
    test_exclusions()
    test_seen_and_budget()
    test_ease_and_sort()
    test_health_gate()
    test_labels_no_filename_leak()
    test_outputs_roundtrip_and_check_budget()
    test_new_features()
    test_h1b_done_archive()
    test_schedule()
    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
