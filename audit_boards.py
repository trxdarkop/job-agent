"""
Check every configured Greenhouse / Lever / Ashby / SmartRecruiters board and
find where dead ones moved.

    python audit_boards.py            # report only
    python audit_boards.py --json out.json

Companies switch ATS without notice; the board API then 404s forever and the
fetcher silently returns nothing (73% of boards were dead before the
2026-11-06 audit). For every 404 this probes the same name — plus common
variants (-inc, -labs, -ai, hyphens dropped) — on the other two ATSes and
reports any live board it finds. It never edits sources.py; paste the
suggestions in by hand.
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from sources import ASHBY_COMPANIES, GREENHOUSE_COMPANIES, LEVER_COMPANIES, SMARTRECRUITERS_COMPANIES

_S = requests.Session()
_S.headers["User-Agent"] = "JobAggregator/1.0 (personal job search tool)"
_SUFFIXES = ("-com", "-inc", "-io", "-hq", "-labs", "-ai", "-co", "-app", "-tech",
             "-health", "-payments", "-corp", "-security", "-org")


def _get(url, **kw):
    for attempt in range(3):
        try:
            r = _S.get(url, timeout=15, **kw)
            if r.status_code in (429, 500, 502, 503):
                time.sleep(2 * (attempt + 1))
                continue
            return r
        except requests.RequestException:
            time.sleep(1.5 * (attempt + 1))
    return None


def probe(ats: str, slug: str) -> tuple[str, str, int | str, int]:
    """(ats, slug, http_status_or_'error', job_count)"""
    if ats == "greenhouse":
        r = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        count = lambda r: len(r.json().get("jobs", []))
    elif ats == "lever":
        r = _get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
        count = lambda r: len(r.json()) if isinstance(r.json(), list) else 0
    elif ats == "ashby":
        r = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        count = lambda r: len(r.json().get("jobs", []))
    else:
        r = _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 1})
        count = lambda r: r.json().get("totalFound", 0)
    if r is None:
        return (ats, slug, "error", 0)
    try:
        return (ats, slug, r.status_code, count(r) if r.status_code == 200 else 0)
    except ValueError:
        return (ats, slug, r.status_code, 0)


def _variants(slug: str) -> set[str]:
    out = {slug, slug.replace("-", "")}
    out |= {slug[: -len(s)] for s in _SUFFIXES if slug.endswith(s)}
    return {v for v in out if len(v) >= 2}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", help="Also write full results to this file")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args(argv)

    configured = ([("greenhouse", s) for s in GREENHOUSE_COMPANIES] + [("lever", s) for s in LEVER_COMPANIES]
                  + [("ashby", s) for s in ASHBY_COMPANIES]
                  + [("smartrecruiters", c["id"]) for c in SMARTRECRUITERS_COMPANIES])
    print(f"Checking {len(configured)} configured boards…")
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        audit = list(ex.map(lambda t: probe(*t), configured))

    live = {(a, s) for a, s, st, _n in audit if st == 200}
    dead = [(a, s) for a, s, st, _n in audit if st == 404]
    errors = [(a, s, st) for a, s, st, _n in audit if st not in (200, 404)]
    empty = [(a, s) for a, s, st, n in audit if st == 200 and n == 0]
    print(f"  live: {len(live)}   dead (404): {len(dead)}   live but empty: {len(empty)}   errors: {len(errors)}")

    tasks = sorted({(ats, v) for _a, s in dead if _a != "smartrecruiters" for v in _variants(s)
                    for ats in ("greenhouse", "lever", "ashby")} - live)
    found = []
    if tasks:
        print(f"Looking for where {len(dead)} dead boards moved ({len(tasks)} probes)…")
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            found = [r for r in ex.map(lambda t: probe(*t), tasks) if r[2] == 200 and r[3] > 0]

    for a, s in dead:
        print(f"  DEAD   {a:15} {s}")
    for a, s, st in errors:
        print(f"  ERROR  {a:15} {s} ({st})")
    for a, s, _st, n in sorted(found, key=lambda r: -r[3]):
        print(f"  FOUND  {a:15} {s:28} {n} jobs")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"audit": audit, "found": found}, f, indent=1)
    return 1 if dead else 0


if __name__ == "__main__":
    sys.exit(main())
