import logging

from fetcher import fetch_all_sources
from filter import apply_filters

logger = logging.getLogger(__name__)


def _dedup(jobs: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out = []
    for job in jobs:
        key = (job["company"].lower(), job["title"].lower())
        if key not in seen:
            seen.add(key)
            out.append(job)
    return out


def aggregate(max_results: int = 500, days: int = 14, per_company_cap: int = 25) -> tuple[list[dict], dict]:
    """
    Returns (jobs, meta) where meta has per-source counts and totals.
    jobs is sorted by posted_at desc, capped at max_results.
    """
    raw_jobs, raw_counts = fetch_all_sources(days=days)
    logger.info("Raw fetched: %d jobs total (%s)", len(raw_jobs), raw_counts)

    filtered = apply_filters(raw_jobs, days=days)
    logger.info("After filter: %d jobs", len(filtered))

    deduped = _dedup(filtered)
    logger.info("After dedup: %d jobs", len(deduped))

    sorted_jobs = sorted(deduped, key=lambda j: j["posted_at"], reverse=True)

    # Cap per-company to keep variety; overflow filled in afterwards
    per_company: dict[str, int] = {}
    diverse: list[dict] = []
    overflow: list[dict] = []
    for job in sorted_jobs:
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
    for j in final:
        s = j["source"]
        final_counts[s] = final_counts.get(s, 0) + 1

    meta = {
        "raw_total": len(raw_jobs),
        "raw_counts": raw_counts,
        "filtered": len(filtered),
        "deduped": len(deduped),
        "final": len(final),
        "final_counts": final_counts,
    }
    return final, meta
