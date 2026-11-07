"""
H1B sponsorship lookup — scrapes h1bdata.info (which aggregates DOL LCA filings)
to show how aggressively a company has sponsored foreign workers historically.

Cached in SQLite for 30 days; parallel prefetch for batch lookups.
"""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

DB_PATH = Path(__file__).parent / "jobs.db"
CACHE_TTL_DAYS = 30
HTTP_TIMEOUT = 12

_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (job-search-agent; personal use)",
})

# Pulls just the tbody rows we need
_ROW_RE = re.compile(
    r'<tr><td><a[^>]*?em=([^&"]+)[^>]*>([^<]+)</a></td>'
    r'<td><a[^>]*>([^<]+)</a></td>'
    r'<td><a[^>]*>([^<]+)</a></td>'
    r'<td><a[^>]*>([^<]+)</a></td>'
    r'<td[^>]*>(\d{2}/\d{2}/\d{4})</td>'
    r'<td[^>]*>(\d{2}/\d{2}/\d{4})</td></tr>',
    re.IGNORECASE,
)


# ── DB cache ──────────────────────────────────────────────────────────────────

@contextmanager
def _conn():
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _init():
    with _conn() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS h1b_cache (
                company        TEXT PRIMARY KEY,
                total          INTEGER,
                by_year_json   TEXT,
                latest_year    INTEGER,
                top_titles_json TEXT,
                top_locations_json TEXT,
                avg_salary     INTEGER,
                fetched_at     TEXT
            )
        """)


def _normalize_company(name: str) -> str:
    """Strip suffixes that hurt matching against H1B data."""
    if not name:
        return ""
    n = name.strip()
    # Drop common corporate suffixes
    for suffix in [", Inc.", ", Inc", ", LLC", ", L.L.C.", ", Ltd.", ", Ltd",
                   ", Corp.", ", Corp", ", Co.", " Inc.", " Inc", " LLC",
                   " Corporation", " Corp", " Limited", " Co.", " Holdings"]:
        if n.endswith(suffix):
            n = n[:-len(suffix)].strip()
    return n


# ── Scraper ───────────────────────────────────────────────────────────────────

def _fetch_one_year(company_norm: str, year: int) -> list | None:
    """Fetch a single year of LCA filings: list of regex match tuples, or None if the request failed."""
    # params= so company names with spaces/& are URL-encoded properly
    url = "https://h1bdata.info/index.php"
    try:
        resp = _SESSION.get(url, params={"em": company_norm, "year": year}, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return None
        return _ROW_RE.findall(resp.text)
    except Exception:
        return None


def _fetch_one(company: str, years_back: int = 5) -> dict | None:
    """
    Hit h1bdata.info for one company across the last N years (in parallel),
    parse all results and aggregate.
    """
    norm = _normalize_company(company)
    if not norm:
        return None

    current_year = datetime.now(timezone.utc).year
    years = list(range(current_year, current_year - years_back, -1))

    # Fetch each year in parallel — h1bdata.info filters by year server-side
    all_rows: list = []
    failed = 0
    with ThreadPoolExecutor(max_workers=min(years_back, 6)) as ex:
        futures = {ex.submit(_fetch_one_year, norm, y): y for y in years}
        for fut in as_completed(futures):
            try:
                rows = fut.result()
            except Exception:
                rows = None
            if rows is None:
                failed += 1
            else:
                all_rows.extend(rows)

    # Every request failed: the site is down or blocking us. Report "unknown"
    # (None, never cached) rather than "no filings", which would be cached for
    # 30 days and brand a heavy sponsor as one that never sponsors.
    if failed == len(years):
        return None

    if not all_rows:
        return {
            "total": 0, "by_year": {}, "latest_year": None,
            "top_titles": [], "top_locations": [], "avg_salary": 0,
        }

    by_year: dict[int, int] = {}
    salaries: list[int] = []
    titles: dict[str, int] = {}
    locations: dict[str, int] = {}

    for _, employer, title, salary, location, submit_date, _ in all_rows:
        # Year from submit_date "MM/DD/YYYY"
        try:
            year = int(submit_date.split("/")[2])
            by_year[year] = by_year.get(year, 0) + 1
        except Exception:
            pass

        # Salary
        sal_clean = salary.replace(",", "").strip()
        try:
            sal = int(sal_clean)
            if 30000 < sal < 1000000:  # sanity range
                salaries.append(sal)
        except ValueError:
            pass

        title_clean = title.strip().upper()
        if title_clean and len(title_clean) < 80:
            titles[title_clean] = titles.get(title_clean, 0) + 1

        loc_clean = location.strip().upper()
        if loc_clean:
            locations[loc_clean] = locations.get(loc_clean, 0) + 1

    avg_salary = int(sum(salaries) / len(salaries)) if salaries else 0
    top_titles = sorted(titles.items(), key=lambda x: -x[1])[:5]
    top_locations = sorted(locations.items(), key=lambda x: -x[1])[:5]
    latest_year = max(by_year.keys()) if by_year else None

    return {
        "total": len(all_rows),
        "by_year": by_year,
        "latest_year": latest_year,
        "top_titles": top_titles,
        "top_locations": top_locations,
        "avg_salary": avg_salary,
    }


# ── Public API ────────────────────────────────────────────────────────────────

def get_h1b_stats(company: str, force_refresh: bool = False) -> dict | None:
    """
    Returns cached H1B stats for a company, fetching if missing or stale.
    Returns dict with: total, by_year, latest_year, top_titles, top_locations,
    avg_salary, fetched_at, fresh. Or None if company name is empty.
    """
    if not company or not company.strip():
        return None

    _init()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CACHE_TTL_DAYS)).isoformat()

    if not force_refresh:
        with _conn() as con:
            row = con.execute(
                "SELECT * FROM h1b_cache WHERE company=? AND fetched_at >= ?",
                (company, cutoff),
            ).fetchone()
        if row:
            return _row_to_stats(row, fresh=True)

    # Fetch
    fetched = _fetch_one(company)
    if fetched is None:
        return None

    now = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        con.execute("""
            INSERT INTO h1b_cache
                (company, total, by_year_json, latest_year, top_titles_json,
                 top_locations_json, avg_salary, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(company) DO UPDATE SET
                total=excluded.total,
                by_year_json=excluded.by_year_json,
                latest_year=excluded.latest_year,
                top_titles_json=excluded.top_titles_json,
                top_locations_json=excluded.top_locations_json,
                avg_salary=excluded.avg_salary,
                fetched_at=excluded.fetched_at
        """, (
            company,
            fetched["total"],
            json.dumps(fetched["by_year"]),
            fetched["latest_year"],
            json.dumps(fetched["top_titles"]),
            json.dumps(fetched["top_locations"]),
            fetched["avg_salary"],
            now,
        ))

    return {
        **fetched,
        "fetched_at": now,
        "fresh": True,
    }


def _row_to_stats(row, fresh: bool) -> dict:
    return {
        "total": row["total"] or 0,
        "by_year": {int(k): v for k, v in json.loads(row["by_year_json"] or "{}").items()},
        "latest_year": row["latest_year"],
        "top_titles": json.loads(row["top_titles_json"] or "[]"),
        "top_locations": json.loads(row["top_locations_json"] or "[]"),
        "avg_salary": row["avg_salary"] or 0,
        "fetched_at": row["fetched_at"],
        "fresh": fresh,
    }


def cached_company_names() -> set[str]:
    """All company names present in the cache (any TTL). One query — used by
    the dashboard to compute the 'not yet loaded' banner without per-company lookups."""
    _init()
    with _conn() as con:
        rows = con.execute("SELECT company FROM h1b_cache").fetchall()
    return {r["company"] for r in rows}


def get_cached_only(company: str) -> dict | None:
    """Return cached stats if present (regardless of TTL), else None. No HTTP."""
    if not company or not company.strip():
        return None
    _init()
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM h1b_cache WHERE company=?",
            (company,),
        ).fetchone()
    return _row_to_stats(row, fresh=False) if row else None


def prefetch_companies(companies: list[str], max_workers: int = 8) -> dict[str, dict]:
    """
    Fetch H1B stats for many companies in parallel. Cached entries skip the HTTP call.
    Returns {company: stats_dict}. None values are filtered out.
    """
    _init()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CACHE_TTL_DAYS)).isoformat()
    results: dict[str, dict] = {}
    to_fetch: list[str] = []

    # First pass: hydrate from cache
    with _conn() as con:
        cached_rows = con.execute(
            "SELECT * FROM h1b_cache WHERE company IN ({}) AND fetched_at >= ?".format(
                ",".join("?" * len(companies))
            ),
            tuple(companies) + (cutoff,),
        ).fetchall() if companies else []
    for row in cached_rows:
        results[row["company"]] = _row_to_stats(row, fresh=True)

    for c in companies:
        if c not in results:
            to_fetch.append(c)

    if not to_fetch:
        return results

    # Second pass: parallel HTTP fetch
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        future_to_co = {ex.submit(get_h1b_stats, c): c for c in to_fetch}
        for fut in as_completed(future_to_co):
            company = future_to_co[fut]
            try:
                stats = fut.result()
                if stats:
                    results[company] = stats
            except Exception:
                pass
    return results


def classify(stats: dict | None) -> str:
    """Bucket the company's H1B history into a velocity tag."""
    if not stats:
        return "unknown"
    total = stats.get("total", 0)
    by_year = stats.get("by_year", {})
    current_year = datetime.now(timezone.utc).year
    recent = by_year.get(current_year, 0) + by_year.get(current_year - 1, 0)

    if total == 0:
        return "none"
    if recent >= 100:
        return "heavy"   # huge sponsor, recent
    if recent >= 20:
        return "active"  # active sponsor recently
    if recent >= 5:
        return "moderate"
    if total >= 10:
        return "historical"  # used to sponsor, less recent
    return "rare"
