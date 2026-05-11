import hashlib
import logging
import os
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from sources import (
    ASHBY_COMPANIES,
    GREENHOUSE_COMPANIES,
    LEVER_COMPANIES,
    WORKDAY_COMPANIES,
)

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
TIMEOUT = 12

BLOCKED_DOMAINS = {"linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com"}


def _make_id(source: str, company: str, job_id: str) -> str:
    raw = f"{source}:{company}:{job_id}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _is_valid_url(url: str) -> bool:
    if not url:
        return False
    return not any(d in url for d in BLOCKED_DOMAINS)


def _snippet(html_or_text: str, max_chars: int = 300) -> str:
    if not html_or_text:
        return ""
    import re
    text = re.sub(r"<[^>]+>", " ", html_or_text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars] + ("…" if len(text) > max_chars else "")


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
        # updated_at format: "2024-04-15T12:30:00.000Z"
        updated_raw = job.get("updated_at", "")
        try:
            posted_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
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
            "company": slug.replace("-", " ").title(),
            "title": title,
            "location": location,
            "posted_at": posted_at,
            "apply_url": apply_url,
            "description_snippet": _snippet(job.get("content", "")),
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
            "description_snippet": _snippet(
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
            "description_snippet": _snippet(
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
            "description_snippet": _snippet(job.get("description", "")),
            "experience_level": _infer_experience(title),
            "work_type": "Remote",
        })
    return results


def fetch_adzuna(pages: int = 5, days: int = 14) -> list[dict]:
    """
    Pulls jobs from Adzuna US job API. Requires ADZUNA_APP_ID and ADZUNA_APP_KEY in .env
    Free tier: 250 requests/day. Register at https://developer.adzuna.com/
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

    results: list[dict] = []
    seen_ids: set[str] = set()

    for role in roles:
        for page in range(1, pages + 1):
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
                break

            for job in data.get("results", []):
                job_id = str(job.get("id", ""))
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                apply_url = job.get("redirect_url", "")
                if not _is_valid_url(apply_url):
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

                results.append({
                    "id": _make_id("adzuna", company, job_id),
                    "source": "adzuna",
                    "company": company,
                    "title": title,
                    "location": location,
                    "posted_at": posted_at,
                    "apply_url": apply_url,
                    "description_snippet": _snippet(job.get("description", "")),
                    "experience_level": _infer_experience(title),
                    "work_type": _infer_work_type(location),
                })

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
                "description_snippet": _snippet(description),
                "experience_level": _infer_experience(job_title),
                "work_type": "Remote",
            })
    except Exception as e:
        logger.debug("We Work Remotely parse error: %s", e)

    return results


def fetch_themuse() -> list[dict]:
    """Fetch jobs from The Muse API (free, no auth required)."""
    base_url = "https://www.themuse.com/api/public/jobs"
    results = []

    # Query remote and US-based jobs across multiple pages
    params_sets = []
    for loc in ["Flexible / Remote", "United States"]:
        for page in range(1, 6):
            params_sets.append({"page": page, "location": loc})
    for cat in ["Software Engineering", "Data Science", "Engineering"]:
        for page in range(1, 4):
            params_sets.append({"page": page, "category": cat})

    for params in params_sets:
        try:
            resp = SESSION.get(base_url, params=params, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug("The Muse page %s: %s", params.get("page"), e)
            continue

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
                "description_snippet": _snippet(job.get("contents", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location, is_remote_flag=is_remote),
            })

    return results


def fetch_usajobs() -> list[dict]:
    """Fetch jobs from USAJobs federal government API (free - requires API key)."""
    if not USAJOBS_API_KEY or not USAJOBS_USER_AGENT:
        return []

    roles = [
        "software engineer", "java developer", "full stack developer",
        "backend developer", "frontend developer", "ai engineer",
        "machine learning engineer", "python developer",
    ]

    results = []
    base_url = "https://data.usajobs.gov/api/search"

    for role in roles:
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
            continue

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
                "description_snippet": _snippet(descriptor.get("PositionSummary", "")),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })

    return results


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
                    "description_snippet": _snippet(job.get("description_short", "") or job.get("description", "")),
                    "experience_level": _infer_experience(title),
                    "work_type": _infer_work_type(location),
                })

            if len(jobs) < 100:
                break  # last page

    return results


def fetch_workday(tenant: dict) -> list[dict]:
    """
    Generic Workday careers fetcher. tenant is a dict with keys:
      name (display name), host (e.g. 'wd5'), tenant (e.g. 'nvidia'),
      site (e.g. 'NVIDIAExternalCareerSite'), search_text (optional, default '')
    """
    name = tenant["name"]
    host = tenant["host"]
    t = tenant["tenant"]
    site = tenant["site"]
    search_text = tenant.get("search_text", "")

    api_url = f"https://{t}.{host}.myworkdayjobs.com/wday/cxs/{t}/{site}/jobs"
    site_url_prefix = f"https://{t}.{host}.myworkdayjobs.com/{site}"

    results = []
    page_size = 20
    max_pages = 12  # cap at 240 jobs per company to keep latency reasonable

    for offset in range(0, max_pages * page_size, page_size):
        body = {
            "appliedFacets": {},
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
                    posted_at = posted_at - timedelta_days(1)
                else:
                    import re as _re
                    m = _re.search(r"(\d+)\s*\+?\s*day", posted_raw)
                    if m:
                        posted_at = posted_at - timedelta_days(int(m.group(1)))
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


def timedelta_days(n):
    """Helper because we already imported datetime+timezone but not timedelta."""
    from datetime import timedelta
    return timedelta(days=n)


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
                "description_snippet": _snippet(description),
                "experience_level": _infer_experience(title),
                "work_type": _infer_work_type(location),
            })
    except Exception as e:
        logger.debug("JobSpy %s iteration error: %s", site, e)

    return results


def fetch_all_sources(max_workers: int = 10, days: int = 5) -> tuple[list[dict], dict[str, int]]:
    """Fetch from all ATS sources in parallel. Returns (jobs, counts_per_source)."""
    tasks = []
    for slug in GREENHOUSE_COMPANIES:
        tasks.append(("greenhouse", slug))
    for slug in LEVER_COMPANIES:
        tasks.append(("lever", slug))
    for slug in ASHBY_COMPANIES:
        tasks.append(("ashby", slug))
    for tenant in WORKDAY_COMPANIES:
        tasks.append(("workday", tenant))
    tasks.append(("amazon", None))
    tasks.append(("remoteok", None))
    tasks.append(("adzuna", None))
    tasks.append(("weworkremotely", None))
    tasks.append(("themuse", None))
    tasks.append(("usajobs", None))
    for site in ["linkedin", "indeed", "glassdoor", "zip_recruiter", "google"]:
        tasks.append(("jobspy", site))

    all_jobs: list[dict] = []
    counts: dict[str, int] = {
        "greenhouse": 0, "lever": 0, "ashby": 0, "workday": 0, "amazon": 0,
        "remoteok": 0, "adzuna": 0, "weworkremotely": 0, "themuse": 0, "usajobs": 0,
        "linkedin": 0, "indeed": 0, "glassdoor": 0, "zip_recruiter": 0, "google": 0,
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
        elif source == "jobspy":
            return slug, fetch_jobspy(slug)
        else:
            return source, []

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_run, t): t for t in tasks}
        for fut in as_completed(futures):
            try:
                source, jobs = fut.result()
                all_jobs.extend(jobs)
                if source in counts:
                    counts[source] += len(jobs)
            except Exception as e:
                logger.debug("Fetch error: %s", e)

    return all_jobs, counts
