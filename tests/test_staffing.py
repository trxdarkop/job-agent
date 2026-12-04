"""
Offline checks for staffing_sources.py against a local fake staffing site (robots.txt,
sitemap index, gzip sitemap, job pages with JSON-LD). No network.

    python tests/test_staffing.py
"""
import gzip
import http.server
import json
import pathlib
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import fetcher  # noqa: E402
import staffing_sources as ss  # noqa: E402

RESULTS: list[tuple[bool, str]] = []
ss.DEFAULT_DELAY = 0


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


TODAY = datetime.now(timezone.utc).date().isoformat()
OLD = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()


def job_page(title, date="2026-12-01T00:00:00Z", emp="Contract", nested=False, desc="<p>Build &amp; ship APIs.</p>",
             city="Austin", region="TX"):
    jp = {"@type": "JobPosting", "title": title, "datePosted": date, "employmentType": emp, "description": desc,
          "hiringOrganization": {"@type": "Organization", "name": ""},
          "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "streetAddress": "N/A",
                                                        "addressLocality": city, "addressRegion": region,
                                                        "addressCountry": "US"}}}
    doc = {"@context": "https://schema.org", "@type": "WebPage", "mainEntity": jp} if nested else jp
    return f'<html><head><title>x</title><script type="application/ld+json">{json.dumps(doc)}</script></head></html>'


class Site:
    def __init__(self):
        self.hits: list[str] = []
        self.fail_paths: set[str] = set()
        site = self
        self.pages = {
            "/us/en/job/austin-tx/senior-software-engineer/101": job_page("Senior Software Engineer", nested=True),
            "/us/en/job/dallas-tx/java-developer/102": job_page("Java Developer", date="20261203T021349"),
            "/us/en/job/austin-tx/accounts-payable-clerk/103": job_page("Accounts Payable Clerk"),
            "/us/en/job/austin-tx/python-developer/104": job_page("Python Developer"),          # lastmod too old
            "/us/en/job/blocked/python-developer/105": job_page("Blocked Python Developer"),    # robots Disallow
            "/us/en/job/austin-tx/devops-engineer/106": "ERR",                                   # server error
            "/us/en/job/austin-tx/full-stack-developer/107": job_page("Full Stack Developer &#8211; AI", emp=["Temp", "Contract"], desc="<div>" + "x " * 400 + "</div>"),
            "/us/en/job/austin-tx/backend-engineer/108": "<html>no structured data</html>",
        }

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.hits.append(self.path)
                if self.path == "/robots.txt":
                    body = (f"User-agent: *\nDisallow: /us/en/job/blocked/\nSitemap: {site.base}/sitemap-index.xml\n").encode()
                elif self.path == "/sitemap-index.xml":
                    body = (f"<sitemapindex><sitemap><loc>{site.base}/jobs-1.xml</loc></sitemap>"
                            f"<sitemap><loc>{site.base}/jobs-2.xml.gz</loc></sitemap></sitemapindex>").encode()
                elif self.path == "/jobs-1.xml":
                    def u(p, lm):
                        return f"<url><loc>{site.base}{p}</loc><lastmod>{lm}</lastmod></url>"
                    body = ("<urlset>" + u("/us/en/job/austin-tx/senior-software-engineer/101", TODAY)
                            + u("/us/en/job/dallas-tx/java-developer/102", TODAY)
                            + u("/us/en/job/austin-tx/accounts-payable-clerk/103", TODAY)
                            + u("/us/en/job/austin-tx/python-developer/104", OLD)
                            + u("/us/en/job/blocked/python-developer/105", TODAY)
                            + u("/us/en/job/austin-tx/devops-engineer/106", TODAY)
                            + u("/en/other/senior-software-engineer/999", TODAY)
                            + "</urlset>").encode()
                elif self.path == "/jobs-2.xml.gz":
                    inner = (f"<urlset><url><loc>{site.base}/us/en/job/austin-tx/full-stack-developer/107</loc>"
                             f"<lastmod>{TODAY}</lastmod></url>"
                             f"<url><loc>{site.base}/us/en/job/austin-tx/backend-engineer/108</loc>"
                             f"<lastmod>{TODAY}</lastmod></url></urlset>").encode()
                    body = gzip.compress(inner)
                elif self.path in site.pages:
                    if site.pages[self.path] == "ERR" or self.path in site.fail_paths:
                        self.send_response(500); self.end_headers(); return
                    body = site.pages[self.path].encode()
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def firm(self):
        return {"name": "Acme Staffing", "base": self.base, "job_prefix": "/us/en/job/",
                "slug": lambda p: p.rstrip("/").split("/")[-2]}

    def page_hits(self):
        return [h for h in self.hits if h.startswith("/us/en/job/")]


def main():
    print("=" * 62)
    print("Staffing sources suite")
    print("=" * 62)
    site = Site()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="staffing_"))
    cache_path = tmp / "cache.json"
    try:
        print("\n── first run ──")
        jobs = ss.fetch_staffing(days=5, firms=[site.firm()], cache_path=cache_path)
        by = {j["title"]: j for j in jobs}
        check("keeps the tech jobs with usable data", sorted(by), ["Full Stack Developer – AI", "Java Developer",
                                                                  "Senior Software Engineer"])
        check("non-tech title in the URL is never downloaded", any("accounts-payable" in h for h in site.hits), False)
        check("lastmod older than the window is never downloaded", any("/104" in h for h in site.hits), False)
        check("robots.txt Disallow is honored", any("/blocked/" in h for h in site.hits), False)
        check("URLs outside the job prefix are ignored", any("/en/other/" in h for h in site.hits), False)
        check("gzip sitemap inside a sitemap index is read", "Full Stack Developer – AI" in by, True)
        check("job found via nested @graph/mainEntity JobPosting", "Senior Software Engineer" in by, True)

        j = by["Senior Software Engineer"]
        check("company is the staffing firm", j["company"], "Acme Staffing")
        check("location is City, ST, Country", j["location"], "Austin, TX, US")
        check("apply url is the job page", j["apply_url"], f"{site.base}/us/en/job/austin-tx/senior-software-engineer/101")
        check("source tag", j["source"], "staffing")
        check("description HTML stripped to text", j["description_snippet"], "Build & ship APIs.")
        check("experience inferred from title", j["experience_level"], "Senior")
        check("compact datePosted (20261203T021349) parsed", by["Java Developer"]["posted_at"].date().isoformat(), "2026-12-03")
        check("employmentType list joined", by["Full Stack Developer – AI"]["employment_type"], "Temp, Contract")
        check("HTML entity in title unescaped", "&#8211;" in by["Full Stack Developer – AI"]["title"], False)
        check("full-text off unless asked (dashboard memory)", "description_full" in j, False)
        again = fetcher._make_id("staffing", "Acme Staffing", j["apply_url"])
        check("id is deterministic from firm + url", j["id"], again)

        print("\n── second run (page cache) ──")
        site.hits.clear()
        jobs2 = ss.fetch_staffing(days=5, firms=[site.firm()], cache_path=cache_path)
        refetched = site.page_hits()
        check("same jobs come back from the cache", sorted(x["title"] for x in jobs2), sorted(by))
        # (The shared HTTP session retries a 500 a few times itself, so "tried again" is >= 1 request.)
        check("a page that errored last time is not cached, so it is tried again",
              any(h.endswith("/106") for h in refetched), True)
        check("pages already read are not downloaded again", [h for h in refetched if h.rsplit("/", 1)[1] in ("101", "102", "107")], [])
        check("a page with no JobPosting is remembered too, not re-downloaded",
              any(h.endswith("/108") for h in refetched), False)
        check("cache posted_at survives the JSON round trip", isinstance(jobs2[0]["posted_at"], datetime), True)

        print("\n── cache hygiene ──")
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache["http://old.example/job/1"] = {"t": (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(), "job": None}
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
        ss.fetch_staffing(days=5, firms=[site.firm()], cache_path=cache_path)
        check("entries older than the retention window are pruned",
              "http://old.example/job/1" in json.loads(cache_path.read_text(encoding="utf-8")), False)

        print("\n── failures ──")
        dead = {"name": "Dead", "base": "http://127.0.0.1:1", "job_prefix": "/j/", "slug": lambda p: p}
        check("unreachable site returns [] without raising", ss.fetch_staffing(days=5, firms=[dead], cache_path=None), [])
        check("no cache path: still works", len(ss.fetch_staffing(days=5, firms=[site.firm()], cache_path=None)), 3)

        print("\n── pieces ──")
        check("_parse_dt ISO date", ss._parse_dt("2026-11-30").date().isoformat(), "2026-11-30")
        check("_parse_dt garbage -> None", ss._parse_dt("soon"), None)
        check("extract_jobposting: no script -> None", ss.extract_jobposting("<html></html>"), None)
        check("extract_jobposting: bad JSON ignored", ss.extract_jobposting('<script type="application/ld+json">{oops</script>'), None)
        remote = ss.job_from_page("F", "https://x/y", '<script type="application/ld+json">' + json.dumps(
            {"@type": "JobPosting", "title": "Remote Engineer", "jobLocationType": "TELECOMMUTE"}) + "</script>")
        check("TELECOMMUTE -> Remote", (remote["location"], remote["work_type"]), ("Remote", "Remote"))
        check("page with no title -> skipped", ss.job_from_page("F", "https://x/y", '<script type="application/ld+json">'
              + json.dumps({"@type": "JobPosting", "title": ""}) + "</script>"), None)
        ex_page = job_page("Dev", city="[addressLocality]", region="[addressRegion]").replace('"N/A"', '"Nashville, TN"')
        check("Experis: template placeholders ignored, street field used",
              ss._location(ss.extract_jobposting(ex_page)), "Nashville, TN, US")
        ex_none = job_page("Dev", city="[addressLocality]", region="[addressRegion]")
        check("placeholders with no street give just the country",
              ss._location(ss.extract_jobposting(ex_none)), "US")
        rh = {f["name"]: f for f in ss.FIRMS}["Robert Half"]
        rh_page = job_page("Data Engineer", city="Los Angeles", region="00320")
        rh_url = "/us/en/job/los-angeles-ca/data-engineer/00320-0013537218-usen"
        check("branch code in addressRegion is not used as a state",
              ss._location(ss.extract_jobposting(rh_page)), "Los Angeles, US")
        rh_job = ss.job_from_page("Robert Half", "https://x" + rh_url, rh_page, loc_hint=rh["loc"](rh_url))
        check("Robert Half: state comes from the URL", rh_job["location"], "Los Angeles, CA, US")
        check("a real state in the page data wins over the URL hint",
              ss.job_from_page("F", "https://x/y", job_page("Data Engineer", city="Austin", region="TX"),
                               loc_hint="Dallas, TX, US")["location"], "Austin, TX, US")
        check("URL slug without a state gives no hint", ss._city_state_from_slug("remote"), "")
        check("multi-word city", ss._city_state_from_slug("salt-lake-city-ut"), "Salt Lake City, UT, US")
        check("configured firms", [f["name"] for f in ss.FIRMS], ["Robert Half", "Experis", "Dexian"])
        slug = {f["name"]: f["slug"] for f in ss.FIRMS}
        check("Robert Half slug", slug["Robert Half"]("/us/en/job/miramar-fl/servicenow-developer/01000-9504428616-usen"), "servicenow-developer")
        check("Experis slug", slug["Experis"]("/en/job/415792/network-technician"), "network-technician")
        check("Dexian slug", slug["Dexian"]("/jobs/data-center-hardware-systems-engineer-1025623-21448/"), "data-center-hardware-systems-engineer")
    finally:
        site.server.shutdown()

    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
