import csv
import io
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(__file__).parent / "jobs.db"

STATUSES = ["saved", "applied", "interview", "rejected", "offer"]


@contextmanager
def _conn():
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


_DB_INITIALIZED = False


def init_db():
    """Idempotent schema setup. Runs the real work once per process — every
    tracker call invokes this, and paying CREATE TABLE + 10 ALTER attempts +
    backfill UPDATE on each button click added visible latency."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return
    with _conn() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id               TEXT PRIMARY KEY,
                company          TEXT,
                title            TEXT,
                location         TEXT,
                apply_url        TEXT,
                posted_at        TEXT,
                source           TEXT,
                status           TEXT DEFAULT 'saved',
                applied_at       TEXT,
                last_update      TEXT,
                notes            TEXT DEFAULT '',
                follow_up_date   TEXT,
                experience_level TEXT,
                work_type        TEXT,
                description_snippet TEXT DEFAULT ''
            )
        """)
        # Migrate existing DB: add missing columns
        for col, coltype in [
            ("experience_level", "TEXT"),
            ("work_type", "TEXT"),
            ("description_snippet", "TEXT"),
            ("first_seen", "TEXT"),  # Never updated after insert — for "tracked since" signal
            ("salary_min", "INTEGER"),
            ("salary_max", "INTEGER"),
            ("salary_currency", "TEXT"),
            ("is_vendor", "INTEGER DEFAULT 0"),
            ("vendor_name", "TEXT"),
            ("client_hint", "TEXT"),
        ]:
            try:
                con.execute(f"ALTER TABLE applications ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # Backfill first_seen for existing rows that don't have it set
        con.execute(
            "UPDATE applications SET first_seen = COALESCE(first_seen, last_update, posted_at) "
            "WHERE first_seen IS NULL"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_applications_company ON applications(company)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_applications_vendor ON applications(is_vendor, vendor_name)"
        )
        # Resume-match score cache — scores are deterministic per (job, resume set),
        # so persisting them makes dashboard cold starts fast (no 20s re-score).
        con.execute("""
            CREATE TABLE IF NOT EXISTS match_scores (
                job_id      TEXT,
                resumes_key TEXT,
                payload     TEXT,
                PRIMARY KEY (job_id, resumes_key)
            )
        """)
    _DB_INITIALIZED = True


def load_score_cache() -> dict:
    """{(job_id, resumes_key): (resume_name, score, details)} from disk."""
    init_db()
    with _conn() as con:
        rows = con.execute("SELECT job_id, resumes_key, payload FROM match_scores").fetchall()
    out = {}
    for r in rows:
        try:
            name, score, details = json.loads(r["payload"])
            out[(r["job_id"], r["resumes_key"])] = (name, score, details)
        except Exception:
            pass
    return out


def save_scores(entries: dict) -> None:
    """Write-through for newly computed match scores. entries keyed like load_score_cache."""
    if not entries:
        return
    init_db()
    with _conn() as con:
        con.executemany(
            "INSERT OR REPLACE INTO match_scores (job_id, resumes_key, payload) VALUES (?, ?, ?)",
            [(jid, rk, json.dumps(list(val))) for (jid, rk), val in entries.items()],
        )


def purge_score_cache(keep_prefix: str = "") -> int:
    """
    Drop cached match scores that a different scorer generation produced.

    Without this the DB serves a mix of generations — it currently holds rows
    from before and after the lang_bonus change, so the same corpus renders with
    two incompatible score scales.
    """
    init_db()
    with _conn() as con:
        if keep_prefix:
            cur = con.execute(
                "DELETE FROM match_scores WHERE resumes_key NOT LIKE ?", (keep_prefix + "%",)
            )
        else:
            cur = con.execute("DELETE FROM match_scores")
        return cur.rowcount or 0


def upsert_jobs(jobs: list[dict], notify: bool = True) -> list[dict]:
    """
    Insert new jobs (preserving user-edit fields like notes/status), and bump
    last_update on duplicates. Returns the list of jobs that were *new* (not
    already in the DB) — caller can fire webhooks on these. notify=False skips
    the new-job webhooks (e.g. importing jobs you've already been shown).
    """
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    newly_inserted: list[dict] = []
    with _conn() as con:
        for job in jobs:
            posted = job["posted_at"]
            if isinstance(posted, datetime):
                posted = posted.isoformat()
            cur = con.execute("""
                INSERT OR IGNORE INTO applications
                    (id, company, title, location, apply_url, posted_at, source,
                     last_update, experience_level, work_type, description_snippet,
                     first_seen, salary_min, salary_max, salary_currency,
                     is_vendor, vendor_name, client_hint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                job["id"], job["company"], job["title"], job["location"],
                job["apply_url"], posted, job["source"], now,
                job.get("experience_level", "Mid"), job.get("work_type", "Onsite"),
                job.get("description_snippet", ""),
                now,
                job.get("salary_min"), job.get("salary_max"), job.get("salary_currency"),
                int(job.get("is_vendor") or 0),
                job.get("vendor_name", ""),
                job.get("client_hint", ""),
            ))
            # sqlite3 sets rowcount=1 only when the INSERT actually inserted a row.
            if cur.rowcount == 1:
                newly_inserted.append(job)
            # Always bump last_update — tells us the job is still actively listed
            con.execute(
                """UPDATE applications
                   SET last_update=?, is_vendor=?, vendor_name=?, client_hint=?
                   WHERE id=?""",
                (
                    now,
                    int(job.get("is_vendor") or 0),
                    job.get("vendor_name", ""),
                    job.get("client_hint", ""),
                    job["id"],
                ),
            )

    if newly_inserted and notify:
        try:
            from webhooks import notify_new_jobs
            notify_new_jobs(newly_inserted)
        except Exception:
            pass  # webhooks must never break ingestion
    return newly_inserted


def set_status(job_id: str, status: str, notes: str = None):
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        if status == "applied":
            con.execute(
                "UPDATE applications SET status=?, applied_at=?, last_update=? WHERE id=?",
                (status, now, now, job_id),
            )
        else:
            con.execute(
                "UPDATE applications SET status=?, last_update=? WHERE id=?",
                (status, now, job_id),
            )
        if notes is not None:
            con.execute("UPDATE applications SET notes=? WHERE id=?", (notes, job_id))


def set_notes(job_id: str, notes: str):
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        con.execute(
            "UPDATE applications SET notes=?, last_update=? WHERE id=?",
            (notes, now, job_id),
        )


def set_follow_up(job_id: str, follow_up_date: str):
    """follow_up_date: ISO date string YYYY-MM-DD or empty string to clear."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        con.execute(
            "UPDATE applications SET follow_up_date=?, last_update=? WHERE id=?",
            (follow_up_date or None, now, job_id),
        )


def get_all_jobs() -> list[dict]:
    init_db()
    with _conn() as con:
        rows = con.execute("SELECT * FROM applications ORDER BY posted_at DESC").fetchall()
    return [dict(r) for r in rows]


def get_jobs_by_status(status: str) -> list[dict]:
    init_db()
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM applications WHERE status=? ORDER BY last_update DESC",
            (status,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_funnel_stats() -> dict:
    init_db()
    with _conn() as con:
        rows = con.execute(
            "SELECT status, COUNT(*) as cnt FROM applications GROUP BY status"
        ).fetchall()
    counts = {s: 0 for s in STATUSES}
    for row in rows:
        counts[row["status"]] = row["cnt"]
    total = sum(counts.values())
    applied = counts.get("applied", 0)
    interview = counts.get("interview", 0)
    offer = counts.get("offer", 0)
    return {
        "counts": counts,
        "total": total,
        "response_rate": round(interview / applied * 100, 1) if applied else 0,
        "offer_rate": round(offer / applied * 100, 1) if applied else 0,
    }


def get_due_follow_ups(today: date = None) -> list[dict]:
    if today is None:
        today = date.today()
    today_str = today.isoformat()
    init_db()
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM applications
               WHERE follow_up_date IS NOT NULL AND follow_up_date <= ?
               ORDER BY follow_up_date ASC""",
            (today_str,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_job(job_id: str):
    init_db()
    with _conn() as con:
        con.execute("DELETE FROM applications WHERE id=?", (job_id,))


def source_exists(source: str) -> bool:
    """Lightweight check — returns True if at least one job from this source exists."""
    init_db()
    with _conn() as con:
        row = con.execute(
            "SELECT 1 FROM applications WHERE source=? LIMIT 1", (source,)
        ).fetchone()
    return row is not None


def search_jobs(query: str) -> list[dict]:
    """Full-text search across title, company, location, description."""
    init_db()
    q = f"%{query}%"
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM applications
               WHERE title LIKE ? OR company LIKE ? OR location LIKE ?
                  OR description_snippet LIKE ? OR notes LIKE ?
               ORDER BY posted_at DESC""",
            (q, q, q, q, q),
        ).fetchall()
    return [dict(r) for r in rows]


def get_source_breakdown() -> dict[str, int]:
    """Count of jobs per source."""
    init_db()
    with _conn() as con:
        rows = con.execute(
            "SELECT source, COUNT(*) as cnt FROM applications GROUP BY source ORDER BY cnt DESC"
        ).fetchall()
    return {row["source"]: row["cnt"] for row in rows}


def get_company_stats() -> dict[str, dict]:
    """
    Per-company hiring signals derived from the seen-jobs DB.
    Returns {company: {total, active_7d, active_30d, fresh_7d, unique_titles,
                       first_seen, last_active, days_tracked, velocity}}
    where velocity is one of: hot, active, steady, quiet, single, ghost.
    """
    init_db()
    now = datetime.now(timezone.utc)
    cutoff_7d = (now - timedelta(days=7)).isoformat()
    cutoff_30d = (now - timedelta(days=30)).isoformat()

    with _conn() as con:
        rows = con.execute("""
            SELECT
                company,
                COUNT(*) as total,
                COUNT(DISTINCT title) as unique_titles,
                SUM(CASE WHEN last_update >= ? THEN 1 ELSE 0 END) as active_7d,
                SUM(CASE WHEN last_update >= ? THEN 1 ELSE 0 END) as active_30d,
                SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END) as fresh_7d,
                MIN(COALESCE(first_seen, last_update, posted_at)) as first_seen,
                MAX(last_update) as last_active
            FROM applications
            WHERE company IS NOT NULL AND company != ''
            GROUP BY company
        """, (cutoff_7d, cutoff_30d, cutoff_7d)).fetchall()

    out = {}
    for r in rows:
        company = r["company"]
        total = r["total"] or 0
        active_7d = r["active_7d"] or 0
        active_30d = r["active_30d"] or 0
        fresh_7d = r["fresh_7d"] or 0
        unique_titles = r["unique_titles"] or 0

        # Days tracked (since first job seen)
        days_tracked = 0
        if r["first_seen"]:
            try:
                fs = datetime.fromisoformat(r["first_seen"].replace("Z", "+00:00"))
                if fs.tzinfo is None:
                    fs = fs.replace(tzinfo=timezone.utc)
                days_tracked = (now - fs).days
            except Exception:
                pass

        # Days since last activity
        days_since_active = 999
        if r["last_active"]:
            try:
                la = datetime.fromisoformat(r["last_active"].replace("Z", "+00:00"))
                if la.tzinfo is None:
                    la = la.replace(tzinfo=timezone.utc)
                days_since_active = (now - la).days
            except Exception:
                pass

        # Velocity classification — what to tell the user about this company
        if total == 1 and days_since_active > 14:
            velocity = "ghost"   # single posting, no follow-up — likely fake/stale
        elif total == 1:
            velocity = "single"  # single posting, recent — could be legit niche role
        elif active_7d >= 10 and fresh_7d >= 3:
            velocity = "hot"     # large active req base + new postings this week
        elif active_7d >= 5 or (active_7d >= 2 and fresh_7d >= 1):
            velocity = "active"  # consistently posting
        elif active_30d >= 3:
            velocity = "steady"  # posting periodically
        elif days_since_active > 21:
            velocity = "quiet"   # has history but went silent
        else:
            velocity = "steady"

        out[company] = {
            "total": total,
            "active_7d": active_7d,
            "active_30d": active_30d,
            "fresh_7d": fresh_7d,
            "unique_titles": unique_titles,
            "first_seen": r["first_seen"],
            "last_active": r["last_active"],
            "days_tracked": days_tracked,
            "days_since_active": days_since_active,
            "velocity": velocity,
        }
    return out


def get_weekly_trend(weeks: int = 8) -> list[dict]:
    """Weekly application submission counts for the last N weeks."""
    init_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(weeks=weeks)).isoformat()
    with _conn() as con:
        rows = con.execute(
            """SELECT DATE(applied_at, 'weekday 0', '-6 days') as week_start,
                      COUNT(*) as cnt
               FROM applications
               WHERE status IN ('applied','interview','offer') AND applied_at >= ?
               GROUP BY week_start ORDER BY week_start""",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_location_breakdown() -> dict[str, int]:
    """Count of jobs per work_type."""
    init_db()
    with _conn() as con:
        rows = con.execute(
            "SELECT work_type, COUNT(*) as cnt FROM applications GROUP BY work_type ORDER BY cnt DESC"
        ).fetchall()
    return {(row["work_type"] or "Unknown"): row["cnt"] for row in rows}


def get_salary_stats() -> dict:
    """Salary distribution + per-source averages. Skips jobs without salary data."""
    init_db()
    with _conn() as con:
        rows = con.execute(
            """SELECT source, salary_min, salary_max
               FROM applications
               WHERE salary_min IS NOT NULL AND salary_max IS NOT NULL
                 AND salary_min > 0 AND salary_max >= salary_min"""
        ).fetchall()
    midpoints: list[int] = []
    by_source: dict[str, list[int]] = {}
    for r in rows:
        mid = (r["salary_min"] + r["salary_max"]) // 2
        midpoints.append(mid)
        by_source.setdefault(r["source"], []).append(mid)
    source_avgs = {s: int(sum(v) / len(v)) for s, v in by_source.items() if v}
    return {
        "midpoints": sorted(midpoints),
        "total_with_salary": len(midpoints),
        "median": midpoints[len(midpoints) // 2] if midpoints else 0,
        "by_source_avg": dict(sorted(source_avgs.items(), key=lambda x: -x[1])),
    }


def get_experience_breakdown() -> dict[str, int]:
    """Count of jobs per experience level."""
    init_db()
    with _conn() as con:
        rows = con.execute(
            "SELECT experience_level, COUNT(*) as cnt FROM applications GROUP BY experience_level ORDER BY cnt DESC"
        ).fetchall()
    return {(row["experience_level"] or "Unknown"): row["cnt"] for row in rows}


def export_csv() -> str:
    """Export all applications to CSV string."""
    init_db()
    jobs = get_all_jobs()
    if not jobs:
        return ""
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=jobs[0].keys())
    writer.writeheader()
    writer.writerows(jobs)
    return output.getvalue()


def bulk_update_status(job_ids: list[str], new_status: str):
    """Update multiple jobs to the same status."""
    if new_status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        for job_id in job_ids:
            if new_status == "applied":
                con.execute(
                    "UPDATE applications SET status=?, applied_at=?, last_update=? WHERE id=?",
                    (new_status, now, now, job_id),
                )
            else:
                con.execute(
                    "UPDATE applications SET status=?, last_update=? WHERE id=?",
                    (new_status, now, job_id),
                )
