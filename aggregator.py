from datetime import datetime, timezone
import logging
import re

from fetcher import fetch_all_sources
from filter import apply_filters

logger = logging.getLogger(__name__)

# Match salary patterns commonly found in titles / descriptions:
#   "$120,000 - $160,000"   "$120k - $160k"   "$120k+"   "120k-160k USD"
_SAL_RANGE_FULL = re.compile(
    r"\$?\s*(\d{2,3})[,]?(\d{3})\s*(?:-|–|—|to)\s*\$?\s*(\d{2,3})[,]?(\d{3})", re.I,
)
_SAL_RANGE_K = re.compile(
    r"\$?\s*(\d{2,3}(?:\.\d)?)\s*k\s*(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:\.\d)?)\s*k", re.I,
)
_SAL_SINGLE_FULL = re.compile(r"\$\s*(\d{2,3})[,]?(\d{3})\b")
_SAL_SINGLE_K = re.compile(r"\$\s*(\d{2,3}(?:\.\d)?)\s*k\b", re.I)


def _extract_salary(text: str) -> tuple[int | None, int | None]:
    """Pull a (min, max) salary in USD from free text. Returns (None, None) if no plausible range."""
    if not text:
        return (None, None)

    m = _SAL_RANGE_FULL.search(text)
    if m:
        try:
            lo = int(m.group(1) + m.group(2))
            hi = int(m.group(3) + m.group(4))
            if 20000 <= lo <= hi <= 1_000_000:
                return (lo, hi)
        except ValueError:
            pass

    m = _SAL_RANGE_K.search(text)
    if m:
        try:
            lo = int(float(m.group(1)) * 1000)
            hi = int(float(m.group(2)) * 1000)
            if 20000 <= lo <= hi <= 1_000_000:
                return (lo, hi)
        except ValueError:
            pass

    # Fall back to single-value matches (used as both min and max).
    m = _SAL_SINGLE_FULL.search(text)
    if m:
        try:
            v = int(m.group(1) + m.group(2))
            if 20000 <= v <= 1_000_000:
                return (v, v)
        except ValueError:
            pass

    m = _SAL_SINGLE_K.search(text)
    if m:
        try:
            v = int(float(m.group(1)) * 1000)
            if 20000 <= v <= 1_000_000:
                return (v, v)
        except ValueError:
            pass

    return (None, None)


def _enrich_salary(jobs: list[dict]) -> None:
    """In-place: fill salary_min/salary_max for jobs that don't already have them."""
    for job in jobs:
        if job.get("salary_min") and job.get("salary_max"):
            continue
        text = (job.get("title") or "") + " " + (job.get("description_snippet") or "")
        lo, hi = _extract_salary(text)
        if lo and hi:
            job["salary_min"] = lo
            job["salary_max"] = hi
            job.setdefault("salary_currency", "USD")


# Sources that link straight to the employer's own application form. When the
# same posting also arrives via an aggregator (Adzuna, The Muse, ...), keep the
# direct copy — its link is the real apply form, not a redirect page.
_DIRECT_SOURCES = {"greenhouse", "lever", "ashby", "workday", "workable", "smartrecruiters", "amazon"}

_CO_SUFFIX_RE = re.compile(
    r"[,.]?\s+(inc|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|holdings|technologies|labs|hq)\.?$")


def _norm_company(name: str) -> str:
    """'Twilio Inc.' / 'twilio' / 'Twilio, Inc' → 'twilio', so cross-source copies collide."""
    n = re.sub(r"\s+", " ", (name or "").lower()).strip()
    prev = None
    while prev != n:
        prev, n = n, _CO_SUFFIX_RE.sub("", n).strip()
    return re.sub(r"[^a-z0-9]+", "", n) or (name or "").lower()


def _dedup(jobs: list[dict]) -> list[dict]:
    """First-seen order is kept; within a duplicate group a direct-ATS copy replaces an aggregator one."""
    chosen: dict[tuple, dict] = {}
    order: list[tuple] = []
    for job in jobs:
        if int(job.get("is_vendor") or 0) == 1:
            key = (
                "vendor",
                job.get("company", "").lower(),
                job.get("title", "").lower(),
                job.get("location", "").lower(),
                job.get("client_hint", "").lower(),
                job.get("apply_url", ""),
            )
        else:
            key = (_norm_company(job["company"]), re.sub(r"\s+", " ", job["title"].lower()).strip())
        if key not in chosen:
            chosen[key] = job
            order.append(key)
        elif (job.get("source") in _DIRECT_SOURCES
              and chosen[key].get("source") not in _DIRECT_SOURCES):
            chosen[key] = job
    return [chosen[k] for k in order]


def _safe_posted_at_key(j: dict):
    """Normalize posted_at datetime for safe sorting across naive and aware datetimes."""
    dt = j.get("posted_at")
    if not dt:
        return datetime.min.replace(tzinfo=timezone.utc)
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        # Naive datetime → assume UTC
        return dt.replace(tzinfo=timezone.utc)
    return dt


def aggregate(max_results: int = 1000, days: int = 14, per_company_cap: int = 40,
              max_workers: int | None = None, sources: "set[str] | None" = None) -> tuple[list[dict], dict]:
    """
    Returns (jobs, meta) where meta has per-source counts and totals.
    jobs is sorted by posted_at desc, capped at max_results.

    NOTE: `max_results`/`per_company_cap` only trim the OUTPUT after fetching —
    fetch_all_sources always queries every configured company regardless of
    these values (`days` likewise only reaches the couple of fetchers that
    accept it as an API param; most sources return everything and get
    date-filtered afterward). `max_workers` is the only knob here that
    actually reduces how much is in flight / held in memory at once — pass a
    lower value on a memory-constrained host (see dashboard.py's Render check).
    """
    kwargs = {"days": days}
    if max_workers is not None:
        kwargs["max_workers"] = max_workers
    if sources:
        kwargs["sources"] = set(sources)
    raw_jobs, raw_counts = fetch_all_sources(**kwargs)
    logger.info("Raw fetched: %d jobs total (%s)", len(raw_jobs), raw_counts)

    filtered = apply_filters(raw_jobs, days=days)
    logger.info("After filter: %d jobs", len(filtered))

    _enrich_salary(filtered)

    # Sort newest-first BEFORE dedup so that, for a duplicate (company, title)
    # pair, _dedup keeps the most recent posting rather than whichever the
    # fetchers happened to return first.
    sorted_jobs = sorted(filtered, key=_safe_posted_at_key, reverse=True)

    deduped = _dedup(sorted_jobs)
    logger.info("After dedup: %d jobs", len(deduped))

    # Cap per-company to keep variety; overflow filled in afterwards
    per_company: dict[str, int] = {}
    diverse: list[dict] = []
    overflow: list[dict] = []
    for job in deduped:
        co = job["company"].lower()
        if per_company.get(co, 0) < per_company_cap:
            diverse.append(job)
            per_company[co] = per_company.get(co, 0) + 1
        else:
            overflow.append(job)

    combined = diverse + overflow
    final = combined[:max_results]

    # Count per source in final set
    final_counts: dict[str, int] = {}
    vendor_count = 0
    for j in final:
        s = j["source"]
        final_counts[s] = final_counts.get(s, 0) + 1
        vendor_count += 1 if int(j.get("is_vendor") or 0) == 1 else 0

    meta = {
        "raw_total": len(raw_jobs),
        "raw_counts": raw_counts,
        "filtered": len(filtered),
        "deduped": len(deduped),
        "final": len(final),
        "final_counts": final_counts,
        "vendor_count": vendor_count,
    }
    return final, meta
