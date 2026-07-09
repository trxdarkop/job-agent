# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Python-based job search aggregator + tracker. Fetches US tech listings from ~13 ATS / job-board sources, filters by role + US location + recency, stores in SQLite, surfaces them through a Streamlit dashboard with resume matching, H1B sponsorship signals, AI resume tailoring, and a Playwright-based auto-apply agent.

## Commands

```bash
# Fetch latest jobs into jobs.db
python main.py fetch --days 5 --limit 50

# Launch main dashboard (http://localhost:8502)
python main.py dashboard

# Standalone resume-tailor app (http://localhost:8510)
python -m streamlit run tailor_app.py

# Print follow-ups due today
python main.py follow-ups

# Playwright + Simplify auto-apply loop (Windows; uses real Chrome via CDP)
python main.py auto-apply --status saved [--source greenhouse]

# Install deps
pip install -r requirements.txt
```

`.streamlit/config.toml` sets `headless = true` and `showErrorDetails = true` only — port/address are intentionally NOT pinned there so cloud hosts (Streamlit Community Cloud) can bind their own. Locally, `main.py dashboard` passes `--server.port 8502`.

## Data Flow

```
fetch_all_sources()      # parallel HTTP across ATS platforms (fetcher.py)
    → apply_filters()    # role regex + US-location + recency (filter.py)
    → _dedup()           # by (company.lower(), title.lower())
    → sort by posted_at, cap per_company_cap=25, then max_results=500
    → tracker.upsert_jobs()                   # INSERT OR IGNORE, bumps last_update
    → dashboard pages (Browse / Tracker / Analytics / Follow-Ups / Resumes)
```

`aggregate()` returns `(jobs, meta)` where `meta` tracks raw / filtered / deduped / final counts per source.

## Modules

- **`fetcher.py`** — HTTP fetchers for Greenhouse, Lever, Ashby, Workday, Workable, SmartRecruiters, Amazon, RemoteOK, Adzuna, We Work Remotely, The Muse, USAJobs, Arbeitnow, Jobicy, Remotive, and Himalayas. All normalize to `{id, source, company, title, location, posted_at, apply_url, description_snippet, experience_level, work_type, salary_min?, salary_max?, salary_currency?}`. Jobicy's API returns salary directly; for other sources `aggregator._enrich_salary` regexes `$XXk` / `$XXX,XXX` ranges out of titles + descriptions. Multi-request fetchers (Adzuna, The Muse, USAJobs, Himalayas) parallelize their inner request loops via `_pmap` and dedupe afterwards. **JobSpy is not scheduled in `fetch_all_sources`** — those sites block scraping AND their URLs are on `BLOCKED_DOMAINS` so results were discarded anyway; `fetch_jobspy()` remains callable manually. Full fetch takes ~40-60s.

- **`sources.py`** — Hardcoded list of Greenhouse / Lever / Ashby company slugs. Edit here to add new ATS-board companies.

- **`aggregator.py`** — Pipeline orchestration. `per_company_cap` keeps variety; overflow appended after.

- **`filter.py`** — Three-part filter: 10 role regexes (software engineer, full-stack, backend, frontend, AI/ML, Java/Python/Node/React/Spring), US location detection (state abbrevs, city keywords, plain "Remote"), recency check. ALL three must pass.

- **`tracker.py`** — SQLite layer. Two tables (`applications`, `h1b_cache`). `applications` row id is `SHA1[:16]` of `"source:company:job_id"`. Status set: `saved | applied | interview | rejected | offer`. `first_seen` is set once on insert and never updated — used to tell "tracked since" from "last actively listed". `get_company_stats()` derives a per-company **velocity tag** (`hot | active | steady | quiet | single | ghost`) from `(total, active_7d, fresh_7d, days_since_active)`.

- **`h1b_lookup.py`** — Scrapes h1bdata.info for LCA filings, caches in the `h1b_cache` table for 30 days. `get_cached_only()` is the dashboard's render-time path (no HTTP). `prefetch_companies()` is invoked behind an opt-in "Load H1B data" button (parallel HTTP via ThreadPoolExecutor). `classify(stats)` buckets into `heavy / active / moderate / historical / rare / none / unknown`.

- **`resume_matcher.py`** — PDF/DOCX text extraction. Multi-signal scoring: TF-IDF + bigrams + skill-glossary overlap + **role-intent match** (intents: `backend / frontend / fullstack / ai / data / devops / mobile / senior / junior`). If `sentence-transformers` is installed, a 5th **semantic-embedding signal** replaces bigrams and absorbs part of the TF-IDF weight — embeddings are lazy-loaded (model: `all-MiniLM-L6-v2`, ~80MB) and cached in-process by text hash. Has skill alias map (`js → javascript`, `k8s → kubernetes`, etc.).

- **`resume_tailor.py`** — Anchor-based parser (slices on "Professional Summary:", "Technical Skills:", etc.) + DOCX builder. Generates a tailored resume per job. Lazy-imported in `dashboard.py` to keep cold start fast.

- **`auto_apply.py`** — Playwright + Simplify auto-fill loop. **Windows-only path** (`C:\Program Files\Google\Chrome\...`). Closes Chrome, relaunches it with `--remote-debugging-port=9222` against a side profile (`%LOCALAPPDATA%\GoogleAutoApply`) so the user's main Chrome can stay open. Connects via CDP. Contains hardcoded `PROFILE` and `EDUCATION` dicts; the ATS account password comes from `AUTOAPPLY_PASSWORD` in `.env` (never hardcode it — this file is committed). The dashboard's 🤖 button is hidden when `sys.platform != "win32"` (cloud deployments).

- **`webhooks.py`** — Fires non-blocking POSTs on newly-inserted jobs from `upsert_jobs`. Targets: `WEBHOOK_URL` (generic JSON), `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`. Delivered on a daemon thread; failures are swallowed so ingestion never stalls.

- **`pdf_export.py`** — reportlab-based PDF builder. Two report shapes: full pipeline or applied-only. Called from the Analytics page download buttons.

- **`dashboard.py`** — 5-page Streamlit UI (Browse / Tracker / Analytics / Follow-Ups / Resumes). Heavy on perf-critical caching (see below).

- **`tailor_app.py`** — Standalone Streamlit app focused solely on the resume tailor. Imports CSS helpers from `dashboard.py`.

## SQLite Schema

```
applications(
  id TEXT PRIMARY KEY,           -- SHA1[:16] of "source:company:job_id"
  company, title, location, apply_url, posted_at, source,
  status              TEXT DEFAULT 'saved',
  applied_at, last_update, notes, follow_up_date,
  experience_level, work_type, description_snippet,
  first_seen          TEXT,      -- set once, never updated; used for velocity
  salary_min          INTEGER,
  salary_max          INTEGER,
  salary_currency     TEXT       -- typically "USD"
)

h1b_cache(
  company TEXT PRIMARY KEY, total, by_year_json, latest_year,
  top_titles_json, top_locations_json, avg_salary, fetched_at
)
```

`init_db()` is idempotent and runs schema migrations (`ALTER TABLE ADD COLUMN`) for older DBs. Called once at dashboard module load; **do not sprinkle additional `init_db()` calls** — each one opens a connection.

## Configuration

`.env` (all optional — missing values just skip the feature):
```
ADZUNA_APP_ID=...
ADZUNA_APP_KEY=...
USAJOBS_API_KEY=...
USAJOBS_USER_AGENT=<your-email>

# Webhook alerts (any combination)
WEBHOOK_URL=https://...           # generic JSON POST
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Auto-apply ATS account password (keeps it out of auto_apply.py)
AUTOAPPLY_PASSWORD=...
```

Optional pip extra for semantic resume matching:
```
pip install sentence-transformers
```

## Dashboard Caching Architecture

The dashboard is performance-sensitive — Streamlit reruns the whole script on every interaction.

- **DB caches** (`cached_all_jobs`, `cached_jobs_by_status`, `cached_funnel_stats`, `cached_*_breakdown`, `cached_search_jobs`, `cached_source_exists`, `cached_export_csv`, `cached_pdf_report`) wrap tracker reads with TTL 15–60s. After any DB mutation (`set_status`, `set_notes`, `set_follow_up`, `delete_job`, `upsert_jobs`) **you MUST call `_invalidate_job_caches()`** so the next render sees fresh data.

- **Bulk scoring**: the eager path (sort = "✨ Best match" or min_match > 0) uses `cached_scores_for_jobs(rows_tuple, resumes_key)` — ONE cached call for the whole filtered set. Do not reintroduce a per-row `cached_match_for_job` loop there (one cache lookup per job per rerun cost seconds at a few hundred jobs). `cached_match_for_job` is still used for lazy per-page scoring.

- **Vendor detection** happens at fetch time (`annotate_job_vendor` in the fetch pipeline). `_ensure_vendor_columns` only re-detects rows whose `is_vendor` is NULL (pre-migration DBs) — never re-run detection over all `is_vendor == 0` rows; that's every normal job × ~100 alias regexes per render.

- **CSS**: `_build_css(dark_mode)` is `@st.cache_data`-wrapped (~30KB string). The CSS deliberately omits `backdrop-filter`, `animation: …infinite`, and per-card `fadeUp` keyframes — those caused flicker/jank on every rerun.

- **Resume matching**: `cached_match_for_job` is keyed by job_id + `resumes_key` (concatenated filenames). Eager match scoring across all filtered jobs only runs when `sort_by == "✨ Best match"` OR `min_match > 0` — otherwise scoring is **deferred to the visible page only** (after pagination). Same idea for H1B lookups.

- **Date math**: use vectorized pandas (`pd.to_datetime + .dt.days`) on the jobs DataFrame, not per-row `.apply`.

## Apply-Button Behavior

The browse-card "Apply ↗" is a single button that:
1. Sets status to `applied` + invalidates caches.
2. Stashes the URL in `st.session_state["_apply_open_url"]` + reruns.
3. On the next render, `page_browse` pops that key and injects a `components.v1.html` snippet that dispatches a **synthetic Ctrl+Click on a hidden `<a target="_blank">`** in the parent document — this gets the new tab to open in the background instead of stealing focus. Falls back to `window.open + blur` if the synthetic-modifier event is rejected.

There is intentionally **no auto-switch to the Applied tab** — the user stays on Browse to keep applying. Confirmation is a toast.

## Deployment

Hosted on Streamlit Community Cloud (share.streamlit.io) from the private GitHub repo `trxdarkop/job-agent`, main file `dashboard.py`. Key constraints:
- Cloud storage is **ephemeral** — `jobs.db` resets on app reboot/redeploy. Fetch repopulates it; tracker statuses set in the cloud do not survive a reboot and do not sync with the local DB.
- Resumes are committed to the (private) repo, so resume matching works in the cloud out of the box.
- API keys go in Streamlit Cloud **App settings → Secrets** (exposed as env vars, same names as `.env`).
- Auto-apply is local-Windows-only and hidden in the cloud.

## Known Issues

- JobSpy (LinkedIn / Indeed / Glassdoor / ZipRecruiter) is blocked by those sites; it's removed from the default fetch (see fetcher.py note).
- Resume matcher uses keyword overlap unless sentence-transformers is installed — false negatives on acronyms.
- `auto_apply.py` is Windows + Simplify-extension specific. Hardcoded user profile.
- "Open in background tab" is browser-policy controlled. The synthetic Ctrl+Click trick works in Chrome / Edge / recent Firefox; older Firefox + Safari may still steal focus.
