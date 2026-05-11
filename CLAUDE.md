# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A Python-based job search aggregator and tracker that fetches tech job listings from multiple sources (Greenhouse, Lever, Ashby, RemoteOK, We Work Remotely, The Muse, USAJobs, and via JobSpy: LinkedIn, Indeed, Glassdoor, ZipRecruiter). Jobs are filtered by role, location, and recency, stored in SQLite, and browsed/tracked via a Streamlit dashboard with resume keyword matching.

## Architecture

**Data Flow:**
```
fetch_all_sources() [parallel HTTP from 13+ ATS platforms]
    → apply_filters() [role regex + US location + recency]
    → _dedup() [by company+title]
    → sort & cap [5 per company, max 50 results]
    → tracker.upsert_jobs() [SQLite INSERT OR IGNORE]
    → dashboard [Browse, Tracker, Follow-ups, Resumes pages]
```

**Key Modules:**

- **`fetcher.py`**: HTTP fetchers for each source (Greenhouse, Lever, Ashby, RemoteOK, Adzuna, We Work Remotely, The Muse, USAJobs, JobSpy). All normalize to a common job dict: `{id, source, company, title, location, posted_at, apply_url, description_snippet, experience_level, work_type}`.

- **`aggregator.py`**: Orchestrates fetch → filter → dedup pipeline. Returns `(jobs, meta)` where meta tracks per-source counts.

- **`filter.py`**: Three-part filter: role regex matching (10 patterns: software engineer, full-stack, backend, frontend, AI/ML, Java, Python, Node.js, React, Spring), US location detection (state abbreviations, city keywords, "Remote"), recency (posted within N days).

- **`tracker.py`**: SQLite interface. CRUD for `applications` table (id, company, title, location, source, status, notes, follow_up_date, experience_level, work_type). Statuses: saved, applied, interview, rejected, offer. Funnel metrics via `get_funnel_stats()`. New: `source_exists(source)` for lightweight DB checks.

- **`dashboard.py`**: Streamlit UI (4 pages):
  - **Browse**: Filtered job list with save/apply buttons, resume matching, colored badges per source/work-type/experience.
  - **Tracker**: Kanban 5-stage pipeline (Saved → Applied → Interview → Offer/Rejected) with funnel bar chart.
  - **Follow-ups**: Jobs with due dates, overdue alerts.
  - **Resumes**: Upload PDFs/DOCX, keyword matching scored against jobs.
  - Theme toggle (dark/light) in sidebar; CSS injection for modern styling.

- **`resume_matcher.py`**: PDF/DOCX text extraction (PdfReader, Document), keyword overlap scoring. Returns best resume match per job.

- **`main.py`**: CLI entry point. Subcommands: `fetch [--days 5] [--limit 50]`, `dashboard` (port 8500), `follow-ups`.

**SQLite Schema:**
```
applications(
  id TEXT PRIMARY KEY,              # SHA1[:16] of "source:company:job_id"
  company, title, location, apply_url, posted_at, source, status,
  applied_at, last_update, notes, follow_up_date,
  experience_level, work_type
)
```

## Configuration

**Environment Variables (`.env`):**
```
ADZUNA_APP_ID=<free API key from developer.adzuna.com>
ADZUNA_APP_KEY=<free API key from developer.adzuna.com>
USAJOBS_API_KEY=<free API key from developer.usajobs.gov>
USAJOBS_USER_AGENT=<your-email@example.com>
```

If missing, those sources silently skip. JobSpy (LinkedIn/Indeed etc.) requires `python-jobspy` in `requirements.txt` (installed).

**Streamlit Config (`.streamlit/config.toml`):**
```
[server]
port = 8500
```

## Commands

**Fetch jobs to SQLite:**
```bash
python main.py fetch --days 5 --limit 50
```
Pulls from all sources in parallel, filters, dedupes, saves to `jobs.db`. Shows top 30 results in CLI. Wires `--days` to Adzuna `max_days_old` param.

**Launch dashboard:**
```bash
python main.py dashboard
```
Starts Streamlit on http://localhost:8500. Theme toggle (🌙/☀️) in sidebar. Hybrid, Remote, Onsite work types supported.

**Print due follow-ups:**
```bash
python main.py follow-ups
```

**Install dependencies:**
```bash
pip install -r requirements.txt
```

## Key Patterns & Conventions

**Job Normalization:** All fetchers return the same dict schema. Use `_make_id()`, `_snippet()`, `_infer_experience()`, `_infer_work_type()` helpers for consistency.

**Error Handling:** Fetchers silently skip on error (log debug, return empty list). API keys missing → source skipped. No crashes on bad responses.

**Filtering:** A job must pass ALL three checks (role + US location + recency) or it's dropped. Dedup is by `(company.lower(), title.lower())` only—same title at same company from different locations are deduplicated.

**CSS Theming:** `_inject_css(dark_mode=True/False)` renders one CSS block per page load. Session state `st.session_state.dark_mode` persists theme preference.

**Resume Matching:** Loaded on every Browse page render (cached in memory). Scores based on keyword overlap; low scores (< 30%) indicate poor match. Not shown if no resumes uploaded.

## Recent Improvements (Apr 2026)

- **Fixed**: RSS `<link>` parsing in We Work Remotely fetcher (now uses `<guid>` element).
- **Fixed**: `row.get()` on pandas Series in JobSpy fetcher (now uses safe index check).
- **Fixed**: Adzuna `max_days_old` now wired to `--days` CLI flag.
- **Fixed**: Resume re-save on every Streamlit re-render (now uses `session_state` guard).
- **Fixed**: Checkbox label "Show unsaved only" (changed to "Show saved only").
- **Added**: Dark/light theme toggle in sidebar.
- **Added**: Application pipeline bar chart on Tracker page.
- **Added**: Colored source badges (green=Greenhouse, purple=Lever, orange=WWR, pink=The Muse, etc.).
- **Added**: `source_exists(source)` for efficient DB attribution checks.

## Known Limitations

- LinkedIn, Indeed, Glassdoor, ZipRecruiter: Actively block JobSpy scraper. No jobs returned (graceful fallback).
- Adzuna credentials in `.env` may be expired/invalid (returns 400). Re-register at developer.adzuna.com.
- The Muse API returns mostly business/operations roles (filtered out by role regex). Contributes few dev jobs.
- Resume matching uses simple keyword overlap—no semantic understanding. High false negatives for acronyms (e.g., "React" vs "Rect").
- Dedup by `(company, title)` only—loses jobs posted at multiple offices with same title.

## Future Considerations

- Add more public job APIs (e.g., Arbeitnow, Jobicy).
- Implement proper semantic matching for resumes (embeddings).
- Add salary data extraction and trend visualization.
- Webhook support for real-time job alerts.
- Export application history to CSV/PDF.
