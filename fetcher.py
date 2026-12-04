import hashlib
import html
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from sources import (
    ASHBY_COMPANIES,
    GREENHOUSE_COMPANIES,
    LEVER_COMPANIES,
    SMARTRECRUITERS_COMPANIES,
    WORKABLE_COMPANIES,
    WORKDAY_COMPANIES,
)
from vendor_utils import annotate_job_vendor

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ADZUNA_APP_ID = os.environ.get("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.environ.get("ADZUNA_APP_KEY", "")

USAJOBS_API_KEY = os.environ.get("USAJOBS_API_KEY", "")
USAJOBS_USER_AGENT = os.environ.get("USAJOBS_USER_AGENT", "")

logger = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "JobAggregator/1.0 (personal job search tool)"})
# fetch_all_sources used to run with 32 concurrent workers. Verified by
# instrumenting a real run: that burst of simultaneous brand-new HTTPS
# connections reliably killed whole sources — Workday/Ashby/Workable/
# SmartRecruiters/RemoteOK/We Work Remotely all came back with ZERO jobs,
# every single request failing with SSLEOFError ("EOF occurred in violation of
# protocol"), not just a slow handful. Retries alone didn't fix it (every
# retry hit the same wall); cutting concurrency to 12 did — those sources came
# back with hundreds/thousands of jobs each. A couple of quick retries on top
# absorbs whatever noise remains.
_RETRY = Retry(
    total=3,
    backoff_factor=0.6,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET", "POST"],
)
_ADAPTER = HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=_RETRY)
SESSION.mount("https://", _ADAPTER)
SESSION.mount("http://", _ADAPTER)
TIMEOUT = 12

# Ashby, Workable, and SmartRecruiters each fan out one HTTP request per
# company onto a SINGLE shared host (api.ashbyhq.com, apply.workable.com,
# api.smartrecruiters.com). Even with the global worker count down to a safe
# level, that still means dozens of near-simultaneous requests to one host —
# Workable's API answers that with real HTTP 429s ("too many 429 error
# responses" even after 3 retries). Capping concurrency PER HOST, independent
# of however many total workers fetch_all_sources uses, fixes this at the
# source instead of relying on global throttling to happen to be low enough.
_HOST_LIMITS = {
    "ashby": threading.Semaphore(5),
    "workable": threading.Semaphore(3),
    "smartrecruiters": threading.Semaphore(5),
}


class _RateLimiter:
    """Minimum spacing between requests, shared across every thread that calls wait()."""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._next_ok_at = 0.0

    def wait(self):
        import time
        with self._lock:
            now = time.monotonic()
            delay = self._next_ok_at - now
            self._next_ok_at = max(now, self._next_ok_at) + self.min_interval
        if delay > 0:
            time.sleep(delay)


# Workable's limit turned out to be a REQUEST-RATE cap, not a concurrency one —
# even serialized to 3-at-a-time, 45 companies fired back-to-back still drew
# 429s on every single one (verified: 45/45 failed). Spacing real requests
# ~0.7s apart (one Workable thread at a time, ~32s total for the full list)
# cleared it; the concurrency semaphore above still protects the other hosts.
_WORKABLE_RATE_LIMITER = _RateLimiter(0.7)


def _pmap(fn, items, workers: int = 8) -> list:
    """Run fn over items in a small thread pool; flatten the list results."""
    out: list = []
    items = list(items)
    if not items:
        return out
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        futures = [ex.submit(fn, item) for item in items]
        for fut in as_completed(futures):
            try:
                result = fut.result()
                if result:
                    out.extend(result)
            except Exception as e:
                logger.debug("parallel subtask: %s", e)
    return out

BLOCKED_DOMAINS = {"linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com"}


def _make_id(source: str, company: str, job_id: str) -> str:
    raw = f"{source}:{company}:{job_id}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _is_valid_url(url: str) -> bool:
    if not url:
        return False
    return not any(d in url for d in BLOCKED_DOMAINS)


def _clean_text(html_or_text: str) -> str:
    if not html_or_text:
        return ""
    # Greenhouse's `content` arrives entity-encoded (`&lt;div class=&quot;…`), so
    # the tag regex alone matched nothing and the escaped markup leaked into the
    # snippet — and from there into resume-match tokens ("div", "quot", "nbsp").
    # Unescape before stripping tags, then again for entities that sat inside
    # the markup (`&amp;nbsp;` → `&nbsp;` → nbsp).
    text = re.sub(r"<[^>]+>", " ", html.unescape(html_or_text))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _snippet(html_or_text: str, max_chars: int = 300) -> str:
    text = _clean_text(html_or_text)
    return text[:max_chars] + ("…" if len(text) > max_chars else "")


# build_feed.py turns this on so exclusions (clearance / citizenship) can see
# the whole posting — those requirements usually sit far past the 300-char
# snippet. Off by default: the dashboard runs on 512MB hosts and never needs it.
KEEP_FULL_TEXT = False
FULL_TEXT_MAX = 8000

# Where sources that remember what they've already read keep that memory (the staffing
# reader's page cache). None = no memory, e.g. in the dashboard.
STATE_DIR = None


def _desc(raw: str) -> dict:
    out = {"description_snippet": _snippet(raw)}
    if KEEP_FULL_TEXT:
        out["description_full"] = _clean_text(raw)[:FULL_TEXT_MAX]
    return out


def _infer_experience(title: str) -> str:
    if not title:
        return "Mid"
    t = title.lower()
    if any(x in t for x in ["intern", "co-op", "student", "graduate"]):
        return "Intern"
    if any(x in t for x in ["junior", "jr.", " jr ", "entry", "entry-level"]):
        return "Junior"
    if any(x in t for x in ["senior", "sr.", " sr ", "lead", "principal", "staff", "distinguished"]):
        return "Senior"
    if any(x in t for x in ["manager", "director", "vp ", "head of", "exec", "c-level"]):
        return "Manager"
    return "Mid"


def _infer_work_type(location: str, is_remote_flag: bool = False) -> str:
    if is_remote_flag:
        return "Remote"
    if not location:
        return "Onsite"
    loc = location.lower()
    if "hybrid" in loc:
        return "Hybrid"
    if any(x in loc for x in ["remote", "anywhere", "distributed", "wfh"]):
        return "Remote"
    if loc.strip() in ("", "worldwide", "global"):
        return "Remote"
    return "Onsite"


def _parse_datetime(value: str | int | float | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(int(value), tz=timezone.utc)
        except Exception:
            return datetime.now(timezone.utc)
    raw = str(value).strip()
    if not raw:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        pass
    try:
        return parsedate_to_datetime(raw)
    except Exception:
        return datetime.now(timezone.utc)


def _location_from_parts(*parts: str) -> str:
    cleaned = []
    for part in parts:
        part = str(part or "").strip()
        if part and part not in cleaned:
            cleaned.append(part)
    return ", ".join(cleaned)


def fetch_greenhouse(slug: str) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("Greenhouse %s: %s", slug, e)
        return []

    results = []
    for job in data.get("jobs", []):
        apply_url = job.get("absolute_url", "")
        if not _is_valid_url(apply_url):
            continue
        # first_published, not updated_at: Greenhouse bumps updated_at on any
        # edit, so a posting first published in June showed today's date and
        # passed every recency filter as "new" — on the source that supplies
        # over half of all jobs.
        posted_raw = job.get("first_published") or job.get("updated_at") or ""
        try:
            posted_at = datetime.fromisoformat(posted_raw.replace("Z", "+00:00"))
        except Exception:
            posted_at = datetime.now(timezone.utc)

        location = ""
        loc_obj = job.get("location", {})
        if isinstance(loc_obj, dict):
            location = loc_obj.get("name", "")
        elif isinstance(loc_obj, str):
            location = loc_obj

        title = job.get("title", "")
        results.append({
            "id": _make_id("greenhouse", slug, str(job.get("id", ""))),
            "source": "greenhouse",
            "company": (job.get("company_name") or "").strip() or slug.replace("-", " ").title(),
            "title": title,
            "location": location,
            "posted_at": posted_at,
            "apply_url": apply_url,
            **_desc(job.get("content", "")),
            "experience_level": _infer_experience(title),
            "work_type": _infer_work_type(location),
        })
    return results


def fetch_lever(slug: str) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("Lever %s: %s", slug, e)
        return []

    results = []
    if not isinstance(data, list):
        return []
    for job in data:
        apply_url = job.get("hostedUrl", "")
        if not _is_valid_url(apply_url):
            continue
        # createdAt is epoch ms
        created_ms = job.get("createdAt", 0)
        try:
            posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc)
        except Exception:
            posted_at = datetime.now(timezone.utc)

        categories = job.get("categories", {})
        location = categories.get("location", "")
        title = job.get("text", "")

        results.append({
            "id": _make_id("lever", slug, job.get("id", "")),
            "source": "lever",
            "company": slug.replace("-", " ").title(),
            "title": title,
            "location": location,
            "posted_at": posted_at,
            "apply_url": apply_url,
            **_desc(
                (job.get("description", "") or "") + " " +
                " ".join(l.get("content", "") for l in job.get("lists", []))
            ),
            "experience_level": _infer_experience(title),
            "work_type": _infer_work_type(location),
        })
    return results


def fetch_ashby(slug: str) -> list[dict]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    try:
        with _HOST_LIMITS["ashby"]:
            resp = SESSION.get(url, timeout=TIMEOUT)
        if resp.status_code in (404, 403):
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("Ashby %s: %s", slug, e)
        return []

    results = []
    # Ashby's public API returns {"jobs": [...]}, not "jobPostings"
    for job in data.get("jobs", []) or data.get("jobPostings", []):
        if job.get("isListed") is False:
            continue
        apply_url = job.get("applyUrl") or job.get("jobUrl", "")
        if not apply_url:
            apply_url = f"https://jobs.ashbyhq.com/{slug}/{job.get('id', '')}"
        if not _is_valid_url(apply_url):
            continue

        published_raw = job.get("publishedAt", "")
        try:
            posted_at = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
        except Exception:
            posted_at = datetime.now(timezone.utc)

        location_parts = []
        is_remote = job.get("isRemote", False)
        if is_remote:
            location_parts.append("Remote")
        for loc in job.get("secondaryLocations", []) or []:
            if isinstance(loc, dict):
                location_parts.append(loc.get("location", ""))
            elif isinstance(loc, str):
                location_parts.append(loc)
        primary = job.get("location", "")
        if primary and primary not in location_parts:
            location_parts.insert(0, primary)
        location = ", ".join(filter(None, location_parts))
        title = job.get("title", "")

        results.append({
            "id": _make_id("ashby", slug, job.get("id", "")),
            "source": "ashby",
            "company": slug.replace("-", " ").title(),
            "title": title,
            "location": location,
            "posted_at": posted_at,
            "apply_url": apply_url,
            **_desc(
                job.get("descriptionPlain", "") or job.get("descriptionHtml", "") or ""
            ),
            "experience_level": _infer_experience(title),
            "work_type": _infer_work_type(location, is_remote_flag=is_remote),
        })
    return results


def fetch_remoteok() -> list[dict]:
    url = "https://remoteok.com/api"
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("RemoteOK: %s", e)
        return []

    results = []
    for job in data:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        apply_url = job.get("apply_url") or job.get("url", "")
        if not _is_valid_url(apply_url) or not apply_url:
            continue

        epoch = job.get("epoch", 0)
        try:
            posted_at = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
        except Exception:
            posted_at = datetime.now(timezone.utc)

        location = job.get("location", "Remote")
        if not location:
            location = "Remote"
        title = job.get("position", "")

        results.append({
            "id": _make_id("remoteok", job.get("company", ""), str(job.get("id", ""))),
            "source": "remoteok",
            "company": job.get("company", ""),
            "title": title,
            "location": location,
            "posted_at": posted_at,
            "apply_url": apply_url,
            **_desc(job.get("description", "")),
            "experience_level": _infer_experience(title),
            "work_type": "Remote",
        })
    return results


def fetch_adzuna(pages: int = 2, days: int = 14) -> list[dict]:
    """
    Pulls jobs from Adzuna US job API. Requires ADZUNA_APP_ID and ADZUNA_APP_KEY in .env
    Free tier: 250 requests/day. Register at https://developer.adzuna.com/
    Requests run in parallel (role × page combos); results deduped afterwards.
    """
    if not ADZUNA_APP_ID or not ADZUNA_APP_KEY:
        return []

    roles = [
        "software engineer", "java developer", "full stack developer",
        "backend developer", "frontend developer", "ai engineer",
        "machine learning engineer", "python developer", "node.js developer",
        "react developer", "typescript developer", "devops engineer",
        "site reliability engineer", "cloud engineer", "platform engineer",
        "data engineer", "staff engineer", "senior software engineer",
    ]

    def _one(role_page: tuple[str, int]) -> list[dict]:
        role, page = role_page
        url = f"https://api.adzuna.com/v1/api/jobs/us/search/{page}"
        params = {
            "app_id": ADZUNA_APP_ID,
            "app_key": ADZUNA_APP_KEY,
            "what": role,
            "what_and": "1",
            "content-type": "application/json",
            "results_per_page": 50,
            "max_days_old": days,
        }
        try:
            resp = SESSION.get(url, params=params, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("Adzuna page %d '%s': %s", page, role, e)
            return []

        out = []
        for job in data.get("results", []):
            job_id = str(job.get("id", ""))
            apply_url = job.get("redirect_url", "")
            if not job_id or not _is_valid_url(apply_url):
                continue

            created_raw = job.get("created", "")
            try:
                posted_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            except Exception:
                posted_at = datetime.now(timezone.utc)

            location_obj = job.get("location", {})
            if isinstance(location_obj, dict):
                areas = location_obj.get("area", [])
                location = areas[-1] if areas else ""
            else:
                location = str(location_obj)

            company = job.get("company", {}).get("display_name", "")
            title = job.get("title", "")

            out.append({
                "id": _make_id("adzuna", company, job_id),
                "source": "adzuna",
                "company": company,
                "title": title,
                "location": location,
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(job.get("description", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })
        return out

    combos = [(role, page) for role in roles for page in range(1, pages + 1)]
    raw = _pmap(_one, combos, workers=8)

    # Dedup by Adzuna job id (same posting can match several role queries)
    results: list[dict] = []
    seen_ids: set[str] = set()
    for job in raw:
        if job["id"] in seen_ids:
            continue
        seen_ids.add(job["id"])
        results.append(job)
    return results


def fetch_weworkremotely() -> list[dict]:
    """Fetch jobs from We Work Remotely RSS feed."""
    url = "https://weworkremotely.com/remote-jobs.rss"
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
    except Exception as e:
        logger.debug("We Work Remotely: %s", e)
        return []

    results = []
    try:
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item"):
            title_elem = item.find("title")
            guid_elem = item.find("guid")
            pubdate_elem = item.find("pubDate")
            desc_elem = item.find("description")

            if title_elem is None or (guid_elem is None):
                continue

            title_raw = title_elem.text or ""
            apply_url = (guid_elem.text if guid_elem is not None else "") or ""

            if not _is_valid_url(apply_url):
                continue

            # Title format: "Company: Job Title"
            if ": " in title_raw:
                company, job_title = title_raw.split(": ", 1)
            else:
                company = "We Work Remotely"
                job_title = title_raw

            # Parse pubDate
            posted_at = datetime.now(timezone.utc)
            if pubdate_elem is not None and pubdate_elem.text:
                try:
                    posted_at = parsedate_to_datetime(pubdate_elem.text)
                except Exception:
                    pass

            description = desc_elem.text if desc_elem is not None else ""

            results.append({
                "id": _make_id("weworkremotely", company, apply_url),
                "source": "weworkremotely",
                "company": company.strip(),
                "title": job_title.strip(),
                "location": "Remote",
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(description),
                "experience_level": _infer_experience(job_title),
                "work_type": "Remote",
            })
    except Exception as e:
        logger.debug("We Work Remotely parse error: %s", e)

    return results


def fetch_themuse() -> list[dict]:
    """Fetch jobs from The Muse API (free, no auth required). Pages fetched in parallel."""
    base_url = "https://www.themuse.com/api/public/jobs"

    # Query remote and US-based jobs across multiple pages
    params_sets = []
    for loc in ["Flexible / Remote", "United States"]:
        for page in range(1, 6):
            params_sets.append({"page": page, "location": loc})
    for cat in ["Software Engineering", "Data Science", "Engineering"]:
        for page in range(1, 4):
            params_sets.append({"page": page, "category": cat})

    def _one(params: dict) -> list[dict]:
        results = []
        try:
            resp = SESSION.get(base_url, params=params, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("The Muse page %s: %s", params.get("page"), e)
            return []

        for job in data.get("results", []):
            refs = job.get("refs", {})
            apply_url = refs.get("landing_page") or refs.get("landing_page_url", "")
            if not _is_valid_url(apply_url) or not apply_url:
                continue

            published_raw = job.get("publication_date", "")
            try:
                posted_at = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
            except Exception:
                posted_at = datetime.now(timezone.utc)

            # Extract location
            locations = job.get("locations", [])
            location = locations[0].get("name", "") if locations else ""

            # Infer remote based on location keywords
            is_remote = "remote" in location.lower() or "flexible" in location.lower()

            title = job.get("name", "")
            company_obj = job.get("company", {})
            company = company_obj.get("name", "") if isinstance(company_obj, dict) else str(company_obj)

            results.append({
                "id": _make_id("themuse", company, str(job.get("id", ""))),
                "source": "themuse",
                "company": company,
                "title": title,
                "location": location or "Remote",
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(job.get("contents", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location, is_remote_flag=is_remote),
            })
        return results

    raw = _pmap(_one, params_sets, workers=8)
    # Dedup — the same job can appear under several location/category queries
    out: list[dict] = []
    seen: set[str] = set()
    for job in raw:
        if job["id"] in seen:
            continue
        seen.add(job["id"])
        out.append(job)
    return out


def fetch_usajobs() -> list[dict]:
    """Fetch jobs from USAJobs federal government API (free - requires API key)."""
    if not USAJOBS_API_KEY or not USAJOBS_USER_AGENT:
        return []

    roles = [
        "software engineer", "java developer", "full stack developer",
        "backend developer", "frontend developer", "ai engineer",
        "machine learning engineer", "python developer",
    ]

    base_url = "https://data.usajobs.gov/api/search"

    def _one(role: str) -> list[dict]:
        results = []
        params = {
            "Keyword": role,
            "ResultsPerPage": 25,
            "DatePosted": 5,
        }
        headers = {
            "Host": "data.usajobs.gov",
            "User-Agent": USAJOBS_USER_AGENT,
            "Authorization-Key": USAJOBS_API_KEY,
        }

        try:
            resp = SESSION.get(base_url, params=params, headers=headers, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("USAJobs '%s': %s", role, e)
            return []

        search_result = data.get("SearchResult", {})
        for item in search_result.get("SearchResultItems", []):
            descriptor = item.get("MatchedObjectDescriptor", {})
            job_id = descriptor.get("PositionID", "")
            if not job_id:
                continue

            apply_url = descriptor.get("PositionURI", "")
            if not _is_valid_url(apply_url):
                continue

            # Parse posted date
            posted_raw = descriptor.get("PublicationStartDate", "")
            try:
                posted_at = datetime.fromisoformat(posted_raw.replace("Z", "+00:00"))
            except Exception:
                posted_at = datetime.now(timezone.utc)

            # Location
            locations = descriptor.get("JobLocation", [])
            location = ""
            if locations and isinstance(locations[0], dict):
                location = locations[0].get("LocationName", "")

            title = descriptor.get("PositionTitle", "")
            company = "US Federal Government"

            results.append({
                "id": _make_id("usajobs", company, job_id),
                "source": "usajobs",
                "company": company,
                "title": title,
                "location": location,
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(descriptor.get("PositionSummary", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })
        return results

    raw = _pmap(_one, roles, workers=8)
    out: list[dict] = []
    seen: set[str] = set()
    for job in raw:
        if job["id"] in seen:
            continue
        seen.add(job["id"])
        out.append(job)
    return out


def fetch_amazon() -> list[dict]:
    """Amazon Jobs public JSON API. Returns up to ~600 software-related US jobs."""
    base_url = "https://www.amazon.jobs/en/search.json"
    categories = [
        "software-development", "machine-learning-science",
        "data-science", "solutions-architect", "systems-quality-security-engineering",
    ]
    results = []
    for cat in categories:
        for offset in (0, 100, 200):
            params = {
                "normalized_country_code": "USA",
                "category": cat,
                "result_limit": 100,
                "offset": offset,
                "sort": "recent",
            }
            try:
                resp = SESSION.get(base_url, params=params, timeout=TIMEOUT)
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                logger.debug("Amazon %s offset=%d: %s", cat, offset, e)
                break

            jobs = data.get("jobs", [])
            if not jobs:
                break

            for job in jobs:
                job_id = str(job.get("id_icims") or job.get("id", ""))
                if not job_id:
                    continue

                apply_url = "https://www.amazon.jobs" + (job.get("job_path") or "")
                if not _is_valid_url(apply_url):
                    continue

                # Parse "April  8, 2026" → datetime
                posted_at = datetime.now(timezone.utc)
                posted_raw = job.get("posted_date", "")
                if posted_raw:
                    try:
                        posted_at = datetime.strptime(
                            " ".join(posted_raw.split()), "%B %d, %Y"
                        ).replace(tzinfo=timezone.utc)
                    except Exception:
                        pass

                title = job.get("title", "")
                location = job.get("normalized_location", "") or job.get("location", "")
                company = job.get("company_name", "Amazon")
                # Normalize "Amazon.com Services LLC" → "Amazon"
                if "amazon" in company.lower():
                    company = "Amazon"

                results.append({
                    "id": _make_id("amazon", company, job_id),
                    "source": "amazon",
                    "company": company,
                    "title": title,
                    "location": location,
                    "posted_at": posted_at,
                    "apply_url": apply_url,
                    **_desc(job.get("description_short", "") or job.get("description", "")),
                    "experience_level": _infer_experience(title),
                    "work_type": _infer_work_type(location),
                })

            if len(jobs) < 100:
                break  # last page

    return results


_WORKDAY_TECH_FAMILY = re.compile(
    r"software|technolog|information tech|\bdata\b|digital|developer|\btech\b|engineering|"
    r"\bai\b|machine learning|cyber|cloud|platform", re.I)
_WORKDAY_IT = re.compile(r"\bIT\b")  # case-sensitive: "IT", not "it"


def _workday_tech_facets(api_url: str) -> dict:
    """
    {facetParameter: [value ids]} selecting the tenant's tech job families, or
    {} to fetch everything.

    Without this, the 240 newest postings are whatever the employer posted
    last — for CVS Health (19k open roles) that's 240 pharmacy jobs and zero
    software ones. Keyword search isn't a substitute: some tenants (NVIDIA)
    return search results by relevance, oldest-first, which breaks recency.
    Job-family facets keep Workday's newest-first order. They're read per
    fetch from the tenant itself, so there are no facet ids to maintain.
    """
    try:
        resp = SESSION.post(api_url, json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
                            timeout=TIMEOUT, headers={"Accept": "application/json"})
        facets = resp.json().get("facets", []) if resp.status_code == 200 else []
    except Exception:
        return {}

    def tech_ids(values):
        return [v["id"] for v in values or [] if v.get("id") and
                (_WORKDAY_TECH_FAMILY.search(v.get("descriptor") or "")
                 or _WORKDAY_IT.search(v.get("descriptor") or ""))]

    for f in facets:
        param = f.get("facetParameter") or ""
        if re.search(r"job.?family", param, re.I):
            ids = tech_ids(f.get("values"))
            if ids:
                return {param: ids}
        for sub in f.get("values") or []:  # some tenants nest facet groups one level
            sub_param = sub.get("facetParameter") or ""
            if "values" in sub and re.search(r"job.?family", sub_param, re.I):
                ids = tech_ids(sub["values"])
                if ids:
                    return {sub_param: ids}
    return {}


def fetch_workday(tenant: dict) -> list[dict]:
    """
    Generic Workday careers fetcher. tenant is a dict with keys:
      name (display name), host (e.g. 'wd5'), tenant (e.g. 'nvidia'),
      site (e.g. 'NVIDIAExternalCareerSite'), search_text (optional, default ''),
      all_jobs (optional: True skips the tech job-family filter)
    """
    name = tenant["name"]
    host = tenant["host"]
    t = tenant["tenant"]
    site = tenant["site"]
    search_text = tenant.get("search_text", "")

    api_url = f"https://{t}.{host}.myworkdayjobs.com/wday/cxs/{t}/{site}/jobs"
    site_url_prefix = f"https://{t}.{host}.myworkdayjobs.com/{site}"
    applied_facets = {} if tenant.get("all_jobs") else _workday_tech_facets(api_url)

    results = []
    page_size = 20
    max_pages = 12  # cap at 240 jobs per company to keep latency reasonable

    for offset in range(0, max_pages * page_size, page_size):
        body = {
            "appliedFacets": applied_facets,
            "limit": page_size,
            "offset": offset,
            "searchText": search_text,
        }
        try:
            resp = SESSION.post(api_url, json=body, timeout=TIMEOUT,
                                 headers={"Accept": "application/json"})
            if resp.status_code != 200:
                break
            data = resp.json()
        except Exception as e:
            logger.debug("Workday %s offset=%d: %s", name, offset, e)
            break

        postings = data.get("jobPostings", [])
        if not postings:
            break

        for job in postings:
            ext_path = job.get("externalPath", "")
            apply_url = site_url_prefix + ext_path if ext_path else ""
            if not _is_valid_url(apply_url) or not apply_url:
                continue

            # Parse "Posted X Days Ago" / "Posted Yesterday" / "Posted Today"
            posted_at = datetime.now(timezone.utc)
            posted_raw = job.get("postedOn", "").lower()
            try:
                if "today" in posted_raw or "just" in posted_raw:
                    pass  # already now
                elif "yesterday" in posted_raw:
                    posted_at = posted_at - timedelta(days=1)
                else:
                    import re as _re
                    m = _re.search(r"(\d+)\s*\+?\s*day", posted_raw)
                    if m:
                        posted_at = posted_at - timedelta(days=int(m.group(1)))
            except Exception:
                pass

            title = job.get("title", "")
            location = job.get("locationsText", "")
            job_id = (job.get("bulletFields") or [ext_path])[0] if (job.get("bulletFields") or ext_path) else ext_path

            results.append({
                "id": _make_id("workday", name, str(job_id)),
                "source": "workday",
                "company": name,
                "title": title,
                "location": location,
                "posted_at": posted_at,
                "apply_url": apply_url,
                "description_snippet": "",
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })

        if len(postings) < page_size:
            break

    return results


def fetch_workable(slug: str) -> list[dict]:
    """Fetch public postings from a Workable-hosted career board."""
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    try:
        with _HOST_LIMITS["workable"]:
            _WORKABLE_RATE_LIMITER.wait()
            resp = SESSION.get(url, params={"state": "published"}, timeout=TIMEOUT)
        if resp.status_code in (403, 404):
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("Workable %s: %s", slug, e)
        return []

    jobs = data.get("jobs") or data.get("results") or []
    if not isinstance(jobs, list):
        return []

    results = []
    for job in jobs:
        shortcode = str(job.get("shortcode") or job.get("id") or "")
        if not shortcode:
            continue

        apply_url = (
            job.get("application_url")
            or job.get("applicationUrl")
            or job.get("url")
            or f"https://apply.workable.com/{slug}/j/{shortcode}/"
        )
        if not _is_valid_url(apply_url):
            continue

        title = job.get("title") or job.get("full_title") or ""
        company_obj = job.get("account") if isinstance(job.get("account"), dict) else {}
        company = (
            job.get("account_name")
            or company_obj.get("name")
            or slug.replace("-", " ").title()
        )

        location_parts = []
        for loc in job.get("locations", []) or []:
            if isinstance(loc, dict):
                location_parts.append(
                    _location_from_parts(
                        loc.get("city"),
                        loc.get("region"),
                        loc.get("country"),
                    ) or loc.get("name", "")
                )
            elif isinstance(loc, str):
                location_parts.append(loc)
        if not location_parts and isinstance(job.get("location"), dict):
            loc = job.get("location") or {}
            location_parts.append(
                _location_from_parts(loc.get("city"), loc.get("region"), loc.get("country"))
                or loc.get("name", "")
            )
        elif not location_parts and job.get("location"):
            location_parts.append(str(job.get("location")))
        location = "; ".join(filter(None, location_parts))
        is_remote = bool(job.get("remote") or job.get("telecommuting"))

        results.append({
            "id": _make_id("workable", company, shortcode),
            "source": "workable",
            "company": company,
            "title": title,
            "location": location or ("Remote" if is_remote else ""),
            "posted_at": _parse_datetime(
                job.get("published_on")
                or job.get("published")
                or job.get("created_at")
                or job.get("updated_at")
            ),
            "apply_url": apply_url,
            **_desc(
                job.get("description")
                or job.get("full_description")
                or job.get("requirements", "")
            ),
            "experience_level": _infer_experience(title),
            "work_type": _infer_work_type(location, is_remote_flag=is_remote),
        })
    return results


def fetch_smartrecruiters(company: dict) -> list[dict]:
    """Fetch public postings from SmartRecruiters company boards."""
    display_name = company["name"]
    company_id = company["id"]
    base_url = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
    results = []

    for offset in range(0, 300, 100):
        try:
            with _HOST_LIMITS["smartrecruiters"]:
                resp = SESSION.get(
                    base_url,
                    params={"limit": 100, "offset": offset},
                    timeout=TIMEOUT,
                    headers={"Accept": "application/json"},
                )
            if resp.status_code in (403, 404):
                return results
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("SmartRecruiters %s offset=%d: %s", company_id, offset, e)
            return results

        postings = data.get("content") or data.get("jobs") or []
        if not postings:
            break

        for job in postings:
            job_id = str(job.get("id") or job.get("uuid") or job.get("ref") or "")
            if not job_id:
                continue
            # "ref" is the API endpoint URL — not a browseable page.
            # Always construct the canonical job-page URL directly.
            apply_url = (
                job.get("applyUrl")
                or f"https://jobs.smartrecruiters.com/{company_id}/{job_id}"
            )
            if not _is_valid_url(apply_url):
                continue

            loc = job.get("location") if isinstance(job.get("location"), dict) else {}
            location = _location_from_parts(
                loc.get("city"),
                loc.get("region"),
                loc.get("country"),
            )
            if not location and job.get("location"):
                location = str(job.get("location"))
            title = job.get("name") or job.get("title") or ""
            company_obj = job.get("company") if isinstance(job.get("company"), dict) else {}
            company_name = company_obj.get("name") or display_name
            job_ad = job.get("jobAd") if isinstance(job.get("jobAd"), dict) else {}
            sections = job_ad.get("sections") if isinstance(job_ad.get("sections"), dict) else {}
            description_obj = (
                sections.get("jobDescription")
                if isinstance(sections.get("jobDescription"), dict)
                else {}
            )

            results.append({
                "id": _make_id("smartrecruiters", company_name, job_id),
                "source": "smartrecruiters",
                "company": company_name,
                "title": title,
                "location": location,
                "posted_at": _parse_datetime(
                    job.get("releasedDate") or job.get("createdOn") or job.get("updatedOn")
                ),
                "apply_url": apply_url,
                **_desc(description_obj.get("text", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })

        if len(postings) < 100:
            break

    return results


def fetch_remotive() -> list[dict]:
    """Fetch software/data/cloud jobs from Remotive's public remote-jobs API."""
    url = "https://remotive.com/api/remote-jobs"
    categories = ["software-dev", "devops", "qa", "data", "product"]
    results = []
    seen_ids: set[str] = set()

    for category in categories:
        try:
            resp = SESSION.get(url, params={"category": category}, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("Remotive %s: %s", category, e)
            continue

        for job in data.get("jobs", []) or []:
            job_id = str(job.get("id") or job.get("url") or "")
            if not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            apply_url = job.get("url") or ""
            if not _is_valid_url(apply_url):
                continue

            title = job.get("title") or ""
            company = job.get("company_name") or ""
            location = job.get("candidate_required_location") or "Remote"

            results.append({
                "id": _make_id("remotive", company, job_id),
                "source": "remotive",
                "company": company,
                "title": title,
                "location": location,
                "posted_at": _parse_datetime(job.get("publication_date")),
                "apply_url": apply_url,
                **_desc(job.get("description", "")),
                "experience_level": _infer_experience(title),
                "work_type": "Remote",
            })
    return results


def fetch_himalayas(days: int = 14) -> list[dict]:
    """Fetch recent remote-first postings from Himalayas' public jobs API. Parallel queries."""
    url = "https://himalayas.app/jobs/api"
    queries = [
        "software engineer", "full stack developer", "backend developer",
        "frontend developer", "java developer", "python developer",
        "react developer", "devops engineer", "data engineer",
    ]

    def _one(query_offset: tuple[str, int]) -> list[dict]:
        query, offset = query_offset
        results = []
        try:
            resp = SESSION.get(
                url,
                params={"query": query, "limit": 50, "offset": offset},
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("Himalayas %s offset=%d: %s", query, offset, e)
            return []

        jobs = data.get("jobs") or data.get("results") or []
        for job in jobs:
                job_id = str(
                    job.get("id")
                    or job.get("slug")
                    or job.get("url")
                    or job.get("applicationLink")
                    or ""
                )
                if not job_id:
                    continue

                apply_url = (
                    job.get("applicationLink")
                    or job.get("applyUrl")
                    or job.get("url")
                    or job.get("jobUrl")
                    or ""
                )
                if not _is_valid_url(apply_url):
                    continue

                company_obj = job.get("company") if isinstance(job.get("company"), dict) else {}
                company = (
                    job.get("companyName")
                    or company_obj.get("name")
                    or job.get("company")
                    or ""
                )
                title = job.get("title") or job.get("name") or ""

                loc_parts = []
                for loc in job.get("locations", []) or job.get("regions", []) or []:
                    if isinstance(loc, dict):
                        loc_parts.append(loc.get("name") or loc.get("title") or "")
                    else:
                        loc_parts.append(str(loc))
                location = "; ".join(filter(None, loc_parts)) or job.get("location") or "Remote"
                is_remote = bool(job.get("remote", True))

                results.append({
                    "id": _make_id("himalayas", str(company), job_id),
                    "source": "himalayas",
                    "company": str(company),
                    "title": title,
                    "location": str(location),
                    "posted_at": _parse_datetime(
                        job.get("pubDate")
                        or job.get("publishedAt")
                        or job.get("createdAt")
                        or job.get("date")
                    ),
                    "apply_url": apply_url,
                    **_desc(
                        job.get("description")
                        or job.get("descriptionHtml")
                        or job.get("content", "")
                    ),
                    "experience_level": _infer_experience(title),
                    "work_type": _infer_work_type(str(location), is_remote_flag=is_remote),
                })
        return results

    combos = [(q, off) for q in queries for off in range(0, 200, 50)]
    raw = _pmap(_one, combos, workers=8)
    out: list[dict] = []
    seen: set[str] = set()
    for job in raw:
        if job["id"] in seen:
            continue
        seen.add(job["id"])
        out.append(job)
    return out


def fetch_jobspy(site: str) -> list[dict]:
    """Fetch jobs via python-jobspy for Indeed, LinkedIn, Glassdoor, ZipRecruiter, Google."""
    try:
        from jobspy import scrape_jobs
    except ImportError:
        logger.debug("python-jobspy not installed, skipping %s", site)
        return []

    try:
        jobs_df = scrape_jobs(
            site_name=site,
            search_term="software engineer",
            location="USA",
            results_wanted=25,
            hours_old=120,
        )
    except Exception as e:
        logger.debug("JobSpy %s: %s", site, e)
        return []

    results = []
    try:
        for _, row in jobs_df.iterrows():
            def _g(col, default=""):
                return row[col] if col in row.index and row[col] is not None else default

            apply_url = _g("job_url", "")
            if not _is_valid_url(apply_url) or not apply_url:
                continue

            # Parse posted date if available
            posted_at = datetime.now(timezone.utc)
            posted_raw = _g("date_posted", "")
            if posted_raw:
                try:
                    if isinstance(posted_raw, str):
                        posted_at = datetime.fromisoformat(posted_raw.replace("Z", "+00:00"))
                    elif isinstance(posted_raw, datetime):
                        posted_at = posted_raw if posted_raw.tzinfo else posted_raw.replace(tzinfo=timezone.utc)
                except Exception:
                    pass

            company = str(_g("company", "Unknown")) or "Unknown"
            title = str(_g("title", "")) or ""
            location = str(_g("location", "")) or ""
            description = str(_g("description", "")) or ""

            results.append({
                "id": _make_id(site, company, apply_url),
                "source": site.lower(),
                "company": company,
                "title": title,
                "location": location,
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(description),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })
    except Exception as e:
        logger.debug("JobSpy %s iteration error: %s", site, e)

    return results


def fetch_arbeitnow() -> list[dict]:
    """Arbeitnow public API — global + remote, no auth. https://arbeitnow.com/api/job-board-api"""
    url = "https://www.arbeitnow.com/api/job-board-api"
    results: list[dict] = []
    # API is paginated via ?page=N
    for page in range(1, 4):
        try:
            resp = SESSION.get(url, params={"page": page}, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("Arbeitnow page %s: %s", page, e)
            break

        items = data.get("data", []) or []
        if not items:
            break
        for job in items:
            apply_url = job.get("url") or ""
            if not _is_valid_url(apply_url):
                continue
            created = job.get("created_at")
            posted_at = datetime.now(timezone.utc)
            try:
                # API gives a unix timestamp in `created_at` (integer)
                if isinstance(created, (int, float)):
                    posted_at = datetime.fromtimestamp(int(created), tz=timezone.utc)
                elif isinstance(created, str) and created:
                    posted_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
            except Exception:
                pass

            title = job.get("title") or ""
            company = job.get("company_name") or ""
            location = job.get("location") or ""
            is_remote = bool(job.get("remote", False))

            results.append({
                "id": _make_id("arbeitnow", company, job.get("slug") or apply_url),
                "source": "arbeitnow",
                "company": company,
                "title": title,
                "location": location or ("Remote" if is_remote else ""),
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(job.get("description", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location, is_remote_flag=is_remote),
            })
    return results


def fetch_jobicy() -> list[dict]:
    """Jobicy public API — remote jobs, no auth. https://jobicy.com/api/v2/remote-jobs"""
    url = "https://jobicy.com/api/v2/remote-jobs"
    results: list[dict] = []
    # The API accepts count + industry filters; pull the recent batch.
    for industry in ["dev", "engineering", "data-science", "it"]:
        try:
            resp = SESSION.get(url, params={"count": 50, "industry": industry}, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("Jobicy %s: %s", industry, e)
            continue
        for job in data.get("jobs", []) or []:
            apply_url = job.get("url") or ""
            if not _is_valid_url(apply_url):
                continue
            pub = job.get("pubDate") or ""
            posted_at = datetime.now(timezone.utc)
            try:
                if pub:
                    posted_at = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except Exception:
                pass

            title = job.get("jobTitle") or ""
            company = job.get("companyName") or ""
            geo = job.get("jobGeo") or ""

            results.append({
                "id": _make_id("jobicy", company, str(job.get("id", apply_url))),
                "source": "jobicy",
                "company": company,
                "title": title,
                "location": geo or "Remote",
                "posted_at": posted_at,
                "apply_url": apply_url,
                **_desc(job.get("jobExcerpt") or job.get("jobDescription", "")),
                "experience_level": _infer_experience(title),
                "work_type": "Remote",  # Jobicy is remote-only
                # Jobicy returns salary as integer min/max — pass through for salary pipeline
                "salary_min": _coerce_int(job.get("annualSalaryMin")),
                "salary_max": _coerce_int(job.get("annualSalaryMax")),
                "salary_currency": job.get("salaryCurrency") or "USD",
            })
    return results


def _coerce_int(v) -> int | None:
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def fetch_all_sources(max_workers: int = 16, days: int = 5,
                      sources: "set[str] | None" = None) -> tuple[list[dict], dict[str, int]]:
    """
    Fetch from all ATS sources in parallel. Returns (jobs, counts_per_source).

    max_workers was 32. Measured directly: that many concurrent brand-new HTTPS
    connections reliably caused SSLEOFError across the board, and Workday /
    Ashby / Workable / SmartRecruiters / RemoteOK / We Work Remotely came back
    with EXACTLY ZERO jobs each — not degraded, completely dropped. Cutting
    concurrency in half fixed every one of them in a real re-run (see
    fetcher._HOST_LIMITS for the complementary per-host cap on the sources that
    fan out many companies onto one shared host).

    Note: JobSpy scrapers (LinkedIn / Indeed / Glassdoor / ZipRecruiter / Google)
    are intentionally NOT scheduled here — those sites block scraping AND their
    URLs are on BLOCKED_DOMAINS, so every result was being discarded anyway.
    Dropping them cuts 30-120s off each fetch. fetch_jobspy() remains callable
    manually if that ever changes.
    """
    tasks = []
    for slug in GREENHOUSE_COMPANIES:
        tasks.append(("greenhouse", slug))
    for slug in LEVER_COMPANIES:
        tasks.append(("lever", slug))
    for slug in ASHBY_COMPANIES:
        tasks.append(("ashby", slug))
    for tenant in WORKDAY_COMPANIES:
        tasks.append(("workday", tenant))
    for slug in WORKABLE_COMPANIES:
        tasks.append(("workable", slug))
    for company in SMARTRECRUITERS_COMPANIES:
        tasks.append(("smartrecruiters", company))
    tasks.append(("amazon", None))
    tasks.append(("remoteok", None))
    tasks.append(("adzuna", None))
    tasks.append(("weworkremotely", None))
    tasks.append(("themuse", None))
    tasks.append(("usajobs", None))
    tasks.append(("arbeitnow", None))
    tasks.append(("jobicy", None))
    tasks.append(("remotive", None))
    tasks.append(("himalayas", None))
    # Robert Half, Experis, Dexian (staffing_sources.py). It downloads one page per job,
    # so it only runs where its page cache lives (the feed run's --state-dir) or when
    # asked for by name; the dashboard's fetch would otherwise take many minutes.
    if STATE_DIR or (sources and "staffing" in sources):
        tasks.append(("staffing", None))
    # Optionally fetch only some sources (e.g. {"workday"}: the one GitHub's servers
    # can't reach, fetched from the user's own PC instead).
    if sources:
        tasks = [t for t in tasks if t[0] in sources]

    all_jobs: list[dict] = []
    counts: dict[str, int] = {
        "greenhouse": 0, "lever": 0, "ashby": 0, "workday": 0,
        "workable": 0, "smartrecruiters": 0, "amazon": 0,
        "remoteok": 0, "adzuna": 0, "weworkremotely": 0, "themuse": 0, "usajobs": 0,
        "arbeitnow": 0, "jobicy": 0, "remotive": 0, "himalayas": 0, "staffing": 0,
    }

    def _run(task):
        source, slug = task
        if source == "greenhouse":
            return source, fetch_greenhouse(slug)
        elif source == "lever":
            return source, fetch_lever(slug)
        elif source == "ashby":
            return source, fetch_ashby(slug)
        elif source == "workday":
            return source, fetch_workday(slug)  # slug here is the tenant dict
        elif source == "workable":
            return source, fetch_workable(slug)
        elif source == "smartrecruiters":
            return source, fetch_smartrecruiters(slug)
        elif source == "amazon":
            return source, fetch_amazon()
        elif source == "remoteok":
            return source, fetch_remoteok()
        elif source == "adzuna":
            return source, fetch_adzuna(days=days)
        elif source == "weworkremotely":
            return source, fetch_weworkremotely()
        elif source == "themuse":
            return source, fetch_themuse()
        elif source == "usajobs":
            return source, fetch_usajobs()
        elif source == "arbeitnow":
            return source, fetch_arbeitnow()
        elif source == "jobicy":
            return source, fetch_jobicy()
        elif source == "remotive":
            return source, fetch_remotive()
        elif source == "himalayas":
            return source, fetch_himalayas(days=days)
        elif source == "staffing":
            from staffing_sources import fetch_staffing  # imports this module; keep it lazy
            return source, fetch_staffing(days=days)
        else:
            return source, []

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_run, t): t for t in tasks}
        for fut in as_completed(futures):
            try:
                source, jobs = fut.result()
                all_jobs.extend(annotate_job_vendor(job) for job in jobs)
                if source in counts:
                    counts[source] += len(jobs)
            except Exception as e:
                logger.debug("Fetch error: %s", e)

    return all_jobs, counts
