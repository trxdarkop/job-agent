"""
Staffing-agency job boards that publish a sitemap of their job pages.

The big agencies (Robert Half, Experis, Dexian, ...) aren't on the public ATS feeds
we read elsewhere (Greenhouse, Lever, Ashby), but their sites list every job in a
sitemap so Google can index them, and each job page carries a schema.org JobPosting
(title, location, date posted, employment type, description). This reads exactly
that, politely:

  * robots.txt is fetched per site and every page is checked against it
  * the User-Agent says what this is (fetcher.SESSION's UA)
  * one site at a time, with a delay between pages
  * pages are pre-filtered by the title in the URL, so only plausible tech roles
    are downloaded, and each page is downloaded once (cached in the state dir)

To add an agency, add a FIRMS entry and check it with `python staffing_sources.py`.
"""
import gzip
import json
import logging
import re
import threading
import time
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlparse

import fetcher
from filter import matches_role

logger = logging.getLogger(__name__)

def _city_state_from_slug(seg: str) -> str:
    """'los-angeles-ca' -> 'Los Angeles, CA, US' ('' if the slug doesn't end in a 2-letter state)."""
    parts = [p for p in seg.split("-") if p]
    if len(parts) >= 2 and len(parts[-1]) == 2 and parts[-1].isalpha():
        return f"{' '.join(parts[:-1]).title()}, {parts[-1].upper()}, US"
    return ""


FIRMS = [
    # slug(): the job-title slug from the URL path, used to skip non-tech pages before downloading them.
    # loc(): optional; city/state from the URL, for sites whose page data has no usable state.
    {"name": "Robert Half", "base": "https://www.roberthalf.com", "job_prefix": "/us/en/job/",
     "slug": lambda p: p.rstrip("/").split("/")[-2],
     # Robert Half's page data puts an internal branch code (e.g. 00320) where the state belongs.
     "loc": lambda p: _city_state_from_slug(p.rstrip("/").split("/")[-3])},
    {"name": "Experis", "base": "https://www.experis.com", "job_prefix": "/en/job/",
     "slug": lambda p: p.rstrip("/").split("/")[-1]},
    {"name": "Dexian", "base": "https://dexian.com", "job_prefix": "/jobs/",
     "slug": lambda p: re.sub(r"(-\d+)+$", "", p.rstrip("/").split("/")[-1])},
]

MAX_PAGES_PER_FIRM = 600      # newest first; later runs pick up the rest
MAX_SITEMAP_FILES = 40
DEFAULT_DELAY = 0.3           # seconds between pages on one site, unless robots.txt says more
CACHE_DAYS = 10
PAGE_TIMEOUT = 25

_cache_lock = threading.Lock()


def _get(url: str):
    try:
        return fetcher.SESSION.get(url, timeout=PAGE_TIMEOUT)
    except Exception as e:
        logger.debug("staffing GET %s: %s", url, e)
        return None


def _body(resp) -> str:
    raw = resp.content
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", "replace")


def _parse_dt(s: str):
    s = (s or "").strip()
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def sitemap_job_urls(base: str, job_prefix: str, robots_text: str) -> list[tuple[str, datetime | None]]:
    """Every job-page URL listed in the site's sitemaps, with its lastmod when given."""
    todo = re.findall(r"(?im)^sitemap:\s*(\S+)", robots_text)
    seen: set[str] = set()
    out: dict[str, datetime | None] = {}
    while todo and len(seen) < MAX_SITEMAP_FILES:
        u = todo.pop(0)
        if u in seen:
            continue
        seen.add(u)
        r = _get(u)
        if r is None or r.status_code != 200:
            continue
        for blk in re.findall(r"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", _body(r), re.S):
            loc = re.search(r"<loc>\s*([^<\s]+)", blk)
            if not loc:
                continue
            loc = unescape(loc.group(1))
            lm = re.search(r"<lastmod>\s*([^<\s]+)", blk)
            if loc.endswith((".xml", ".xml.gz")) or "sitemap" in urlparse(loc).path.lower():
                todo.append(loc)
            elif urlparse(loc).path.startswith(job_prefix):
                out[loc] = _parse_dt(lm.group(1)) if lm else None
    return list(out.items())


def _find_jobposting(obj):
    if isinstance(obj, dict):
        t = obj.get("@type") or obj.get("type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            return obj
        for v in obj.values():
            hit = _find_jobposting(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_jobposting(v)
            if hit:
                return hit
    return None


def extract_jobposting(html: str) -> dict | None:
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1), strict=False)
        except ValueError:
            continue
        hit = _find_jobposting(data)
        if hit:
            return hit
    return None


def _location(jp: dict) -> str:
    locs = jp.get("jobLocation")
    locs = locs if isinstance(locs, list) else [locs] if locs else []
    for loc in locs:
        addr = (loc or {}).get("address") if isinstance(loc, dict) else None
        if not isinstance(addr, dict):
            continue
        def _clean(v):
            v = str(v or "").strip()
            return "" if re.fullmatch(r"\[.*\]", v) else v     # unfilled "[addressLocality]" template
        city = _clean(addr.get("addressLocality"))
        region = _clean(addr.get("addressRegion"))
        if re.search(r"\d", region):
            region = ""     # a branch/postal code, not a state
        if not city and not region:
            # Experis leaves the structured fields blank and puts "Nashville, TN" here.
            street = _clean(addr.get("streetAddress"))
            if re.fullmatch(r"[A-Za-z.' -]+,\s*[A-Z]{2}", street):
                city, region = [p.strip() for p in street.rsplit(",", 1)]
        country = addr.get("addressCountry")
        country = (country.get("name") if isinstance(country, dict) else country) or ""
        parts = [p for p in (city if city.upper() != "N/A" else "", region, str(country).strip()) if p]
        if parts:
            return ", ".join(parts)
    if str(jp.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        return "Remote"
    return ""


def job_from_page(firm: str, url: str, html: str, loc_hint: str = "") -> dict | None:
    jp = extract_jobposting(html)
    if not jp:
        return None
    title = unescape(str(jp.get("title") or "")).strip()
    if not title:
        return None
    location = _location(jp)
    if loc_hint and not re.search(r",\s*(?!US\b)[A-Z]{2}\b", location):   # "US" is the country, not a state
        location = loc_hint     # the page data had no state; the URL does
    remote = str(jp.get("jobLocationType") or "").upper() == "TELECOMMUTE"
    posted = _parse_dt(str(jp.get("datePosted") or "")) or datetime.now(timezone.utc)
    emp = jp.get("employmentType")
    emp = ", ".join(emp) if isinstance(emp, list) else str(emp or "")
    job = {
        "id": fetcher._make_id("staffing", firm, url),
        "source": "staffing",
        "company": firm,
        "title": title,
        "location": location,
        "posted_at": posted,
        "apply_url": url,
        "experience_level": fetcher._infer_experience(title),
        "work_type": fetcher._infer_work_type(location, is_remote_flag=remote),
        "employment_type": emp,
    }
    job.update(fetcher._desc(str(jp.get("description") or "")))
    return job


# ── cache: pages already read, so each job page is downloaded once ───────────

def _load_cache(path: Path | None) -> dict:
    if not path:
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(path: Path | None, cache: dict) -> None:
    if not path:
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CACHE_DAYS)).isoformat()
    cache = {u: v for u, v in cache.items() if v.get("t", "") >= cutoff}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache), encoding="utf-8")
    except OSError as e:
        logger.debug("staffing cache write failed: %s", e)


def _job_to_json(job: dict) -> dict:
    return {**job, "posted_at": job["posted_at"].isoformat()}


def _job_from_json(d: dict) -> dict:
    return {**d, "posted_at": _parse_dt(d["posted_at"]) or datetime.now(timezone.utc)}


def fetch_firm(firm: dict, days: int, cache: dict) -> list[dict]:
    name, base, prefix = firm["name"], firm["base"].rstrip("/"), firm["job_prefix"]
    r = _get(base + "/robots.txt")
    if r is None or r.status_code != 200 or "user-agent" not in r.text.lower():
        logger.debug("%s: robots.txt unavailable, skipping", name)
        return []
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(r.text.splitlines())
    ua = fetcher.SESSION.headers.get("User-Agent", "*")
    delay = max(DEFAULT_DELAY, float(rp.crawl_delay(ua) or 0))

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cands = []
    for url, lm in sitemap_job_urls(base, prefix, r.text):
        if lm and lm < cutoff:
            continue                                      # untouched for longer than the window
        try:
            title_slug = firm["slug"](urlparse(url).path)
        except (IndexError, ValueError):
            continue
        if not matches_role(title_slug.replace("-", " ").replace("_", " ")):
            continue                                      # not a tech role we'd keep anyway
        if not rp.can_fetch(ua, url):
            continue
        cands.append((url, lm or datetime.min.replace(tzinfo=timezone.utc)))
    cands.sort(key=lambda c: c[1], reverse=True)

    jobs, fetched_now = [], 0
    for url, _ in cands[:MAX_PAGES_PER_FIRM]:
        with _cache_lock:
            hit = cache.get(url)
        if hit is not None:
            if hit.get("job"):
                jobs.append(_job_from_json(hit["job"]))
            continue
        time.sleep(delay)
        page = _get(url)
        fetched_now += 1
        if page is None or page.status_code != 200:
            continue                                      # not cached: try again next run
        loc_fn = firm.get("loc")
        try:
            loc_hint = loc_fn(urlparse(url).path) if loc_fn else ""
        except (IndexError, ValueError):
            loc_hint = ""
        job = job_from_page(name, url, page.text, loc_hint=loc_hint)
        with _cache_lock:
            cache[url] = {"t": datetime.now(timezone.utc).isoformat(), "job": _job_to_json(job) if job else None}
        if job:
            jobs.append(job)
    logger.debug("%s: %d candidate pages, %d downloaded this run, %d jobs", name, len(cands), fetched_now, len(jobs))
    return jobs


def fetch_staffing(days: int = 5, firms: list[dict] | None = None, cache_path: Path | None = None) -> list[dict]:
    """All configured staffing sites, in parallel across sites (one at a time within a site)."""
    firms = FIRMS if firms is None else firms
    if cache_path is None and getattr(fetcher, "STATE_DIR", None):
        cache_path = Path(fetcher.STATE_DIR) / "staffing_cache.json"
    cache = _load_cache(cache_path)
    with ThreadPoolExecutor(max_workers=max(1, len(firms))) as ex:
        results = list(ex.map(lambda f: fetch_firm(f, days, cache), firms))
    _save_cache(cache_path, cache)
    return [j for r in results for j in r]


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.DEBUG, format="%(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    t0 = time.monotonic()
    out = fetch_staffing(days=5, cache_path=Path(".feed_state") / "staffing_cache.json")
    print(f"{len(out)} jobs in {time.monotonic() - t0:.0f}s")
    for j in out[:8]:
        print(f"  {j['company']:12} {j['title'][:44]:44} | {j['location'][:28]:28} | {j['posted_at'].date()} | {j['employment_type']}")
