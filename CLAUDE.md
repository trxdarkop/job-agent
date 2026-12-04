# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Python-based job search aggregator + tracker. Fetches US tech listings from ~16 ATS / job-board sources, filters by role + US location + recency, stores in SQLite, surfaces them through a Streamlit dashboard with resume matching, H1B sponsorship signals, and AI resume tailoring. (A Playwright auto-apply agent existed but was removed 2026-07 at the user's request — user applies manually.)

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

# Build the daily job queue without writing (needs SHEET_WEBHOOK_URL/SHEET_SECRET in .env)
python build_feed.py --sink sheet --dry-run
# Old static HTML preview
python build_feed.py --sink page --out feed_out --dry-run

# Tests (plain scripts, no pytest)
python tests/test_sheet.py && python tests/test_feed.py && python tests/test_feed_import.py && python tests/test_browse_grouping.py && python tests/test_scoring.py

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

- **`staffing_sources.py`** — `source="staffing"`: Robert Half, Experis, Dexian via robots.txt-listed sitemaps (lastmod inside the 5-day window, `matches_role` on the title slug) then JSON-LD `JobPosting` on each page. Page results cached in `.feed_state/staffing_cache.json` (10 days). Location quirks handled in `_location`/`job_from_page`: Robert Half puts a branch code in `addressRegion` (state comes from the URL slug), Experis leaves `[addressLocality]` placeholders and puts "City, ST" in `streetAddress`. `select_jobs` exempts `source == "staffing"` from `per_company_max`. `fetch_all_sources` only schedules it when `fetcher.STATE_DIR` is set (feed runs) or `sources` names it, so the dashboard fetch never pays for ~250+ uncached page downloads. Not usable (checked Dec 2026): Randstad, TEKsystems, Artech. Dice's internal API was deliberately not used (ToS). Not verified from GitHub IPs yet; if blocked, add `staffing` to the PC task's `--sources`.
- **`fetcher.py`** — HTTP fetchers for Greenhouse, Lever, Ashby, Workday, Workable, SmartRecruiters, Amazon, RemoteOK, Adzuna, We Work Remotely, The Muse, USAJobs, Arbeitnow, Jobicy, Remotive, and Himalayas. All normalize to `{id, source, company, title, location, posted_at, apply_url, description_snippet, experience_level, work_type, salary_min?, salary_max?, salary_currency?}`. Jobicy's API returns salary directly; for other sources `aggregator._enrich_salary` regexes `$XXk` / `$XXX,XXX` ranges out of titles + descriptions. Multi-request fetchers (Adzuna, The Muse, USAJobs, Himalayas) parallelize their inner request loops via `_pmap` and dedupe afterwards. **JobSpy is not scheduled in `fetch_all_sources`** — those sites block scraping AND their URLs are on `BLOCKED_DOMAINS` so results were discarded anyway; `fetch_jobspy()` remains callable manually. Full fetch takes ~40-60s.

- **`sources.py`** — Hardcoded list of Greenhouse / Lever / Ashby company slugs. Edit here to add new ATS-board companies.
  - Every slug was verified live on 2026-11-06. Before that, 427 of 583 boards were 404ing (companies that had moved ATS) and silently returning nothing.
  - `python audit_boards.py` re-checks every board and probes the other ATSes for where dead ones moved. It is report-only.
  - When a source's count drops for no clear reason, run it before assuming an API change.

- **Fetcher data-quality notes:**
  - Greenhouse `posted_at` comes from `first_published`, not `updated_at`. Greenhouse bumps `updated_at` on any edit, so months-old postings looked brand new and passed every recency filter.
  - Greenhouse `company` comes from the API's `company_name`, not `slug.title()`.
  - `_clean_text` unescapes before stripping tags, because Greenhouse content is entity-encoded HTML.
  - Each fetcher builds its description fields via `**_desc(raw)`. That always sets `description_snippet` (300 chars), and also sets `description_full` (up to 8k chars) when `fetcher.KEEP_FULL_TEXT` is True. Only `build_feed.py` sets that flag, for full-text exclusions; it stays off for the dashboard so 512MB hosts don't hold ~100MB of descriptions.
  - `upsert_jobs` doesn't store `description_full`, and scoring still uses only the snippet, so score calibration is unchanged.

- **`aggregator.py`** — Pipeline orchestration. `per_company_cap` keeps variety; overflow appended after.
  - `_dedup` keys on `_norm_company`, which turns "Twilio Inc." and "twilio" into the same key, plus the title.
  - Within a duplicate group, a direct-ATS copy (greenhouse/lever/ashby/workday/workable/smartrecruiters/amazon) replaces an aggregator copy (adzuna, themuse, ...), so the kept link is the real apply form rather than a redirect.
  - `build_feed.job_key` reuses `_norm_company` so the feed's seen-set matches the same way.

- **`filter.py`** — Three-part filter: 10 role regexes (software engineer, full-stack, backend, frontend, AI/ML, Java/Python/Node/React/Spring), US location detection (state abbrevs, city keywords, plain "Remote"), recency check. ALL three must pass.

- **`tracker.py`** — SQLite layer. Two tables (`applications`, `h1b_cache`). `applications` row id is `SHA1[:16]` of `"source:company:job_id"`. Status set: `saved | applied | interview | rejected | offer`. `first_seen` is set once on insert and never updated — used to tell "tracked since" from "last actively listed". `get_company_stats()` derives a per-company **velocity tag** (`hot | active | steady | quiet | single | ghost`) from `(total, active_7d, fresh_7d, days_since_active)`.

- **`h1b_lookup.py`** — Scrapes h1bdata.info for LCA filings, caches in the `h1b_cache` table for 30 days. `get_cached_only()` is the dashboard's render-time path (no HTTP). `prefetch_companies()` is invoked behind an opt-in "Load H1B data" button (parallel HTTP via ThreadPoolExecutor). `classify(stats)` buckets into `heavy / active / moderate / historical / rare / none / unknown`.

- **`resume_matcher.py`** — PDF/DOCX text extraction. Multi-signal scoring: TF-IDF + bigrams + skill-glossary overlap + **role-intent match** (intents: `backend / frontend / fullstack / ai / data / devops / mobile / senior / junior`). If `sentence-transformers` is installed, a 5th **semantic-embedding signal** replaces bigrams and absorbs part of the TF-IDF weight — embeddings are lazy-loaded (model: `all-MiniLM-L6-v2`, ~80MB) and cached in-process by text hash. Has skill alias map (`js → javascript`, `k8s → kubernetes`, etc.). Resume-side features (token set, bigrams, skills, intents, lang) are computed once per resume and cached in `_RESUME_FEATURE_CACHE`, keyed by sha1 of the text. Before that, they were recomputed for every resume on every job. Measured 24.3s → 0.83s for 300 jobs × 5 resumes, with byte-identical scores; `SCORER_VERSION` was deliberately not bumped. If you change scoring math, bump `SCORER_VERSION`, but the feature cache needs no invalidation since it keys on text.
  - Semantic path: `USE_SEMANTIC` (None = auto on import), `embed_many` for batched encodes, and resumes embedded as overlapping ~800-char chunks scored by max-cosine, because MiniLM truncates at 256 tokens and a single embedding only "saw" the resume header.
  - `scorer_cache_key` now includes `sem1-` after the version prefix when semantic is active. Previously installing sentence-transformers silently mixed keyword and semantic scores in `match_scores`.
  - **Evaluated 2026-11-06 on 432 real jobs and not adopted:** rank correlation vs keyword 0.987, same resume 97% of the time, but +~75s per run and every score shifted ~+0.09. The feed has `semantic = false`.

- **`resume_tailor.py`** — Anchor-based parser (slices on "Professional Summary:", "Technical Skills:", etc.) + DOCX builder. Generates a tailored resume per job. Lazy-imported in `dashboard.py` to keep cold start fast.

- **`webhooks.py`** — Fires non-blocking POSTs on newly-inserted jobs from `upsert_jobs`. Targets: `WEBHOOK_URL` (generic JSON), `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`. Delivered on a daemon thread; failures are swallowed so ingestion never stalls.

- **`pdf_export.py`** — reportlab-based PDF builder. Two report shapes: full pipeline or applied-only. Called from the Analytics page download buttons.

- **`dashboard.py`** — 5-page Streamlit UI (Browse / Tracker / Analytics / Follow-Ups / Resumes). Heavy on perf-critical caching (see below).

- **`tailor_app.py`** — Standalone Streamlit app focused solely on the resume tailor. Imports CSS helpers from `dashboard.py`.

- **`build_feed.py`** + **`sheet_sink.py`** + **`sheet/apps_script.gs`** + **`feed_config.toml`** + **`.github/workflows/feed.yml`** — The daily job queue the external browser agent (Muse) works through. It exists because the Streamlit app couldn't serve that use case on free hosting (see Deployment). Every 90 minutes from 6:17 AM to 7:47 PM Eastern, 7 days a week (10 runs/day, ~900 of the 2,000 free Actions minutes/month; a run is ~146s, billed as 3 min). The cron is UTC, so it's written for Eastern *Standard* time and runs an hour later on the Eastern clock during daylight saving; `:17`/`:47` because GitHub drops `:00` runs under load. `test_schedule` in `tests/test_feed.py` guards the window and spacing. Each run calls `aggregate()`, then: health gate → exclusions (clearance/citizen-only, manager titles; vendors only if `include_vendors = false`, shipped `true` because staffing agencies post W2 roles the user wants) → seen-set dedup → `match_resumes` → apply-ease tag by URL host (quick apply / account required / external) → per-company cap → daily budget. It then appends rows to the **"Job Queue" Google Sheet** (`--sink sheet`).
  - **The sheet is the state.** Every row ever added is "seen" (by Job ID and by `job_key`), and rows whose `Added (ET)` starts with today count toward the per-company cap (10/day) and, if `daily_cap > 0`, the daily budget (`sheet_state_to_seen`). The shipped `daily_cap = 0` means unlimited (`remaining_budget` returns `UNLIMITED`), so `--check-budget` never skips. Tests must therefore pass an explicit capped `--config` to anything that expects "cap reached", or `main()` does a real fetch; `tests/test_feed.py` patches `aggregator.aggregate` to raise so that can't happen silently. **Free-minutes math:** an hourly schedule (24 × 3 min × 30 = 2,160/month) would exceed the 2,000 free minutes and the runs would stop around day 28, so the cadence is deliberate. Nothing else persists between runs except the H1B cache (`.feed_state/h1b.json`, carried by `actions/cache`).
  - **Workday runs on the user's PC, not in the cloud.** Verified Dec 2026 with a throwaway workflow: from GitHub's runners Workday returns HTTP 429 (a 28 KB HTML block page) within 0.1s, even on the first request, for most tenants; a few (Adobe, Capital One, Target) squeak through at random. It's an IP-reputation block like Workable's, so retries don't help, and spoofing headers or rotating proxies to get around it is off the table. From the PC the same code returns ~7,900 postings. So `build_feed.py --sources workday` (via `fetch_all_sources(sources=...)`) is run by the Windows scheduled task **"JobQueue Workday (PC)"** → `run_workday_local.ps1`, 6:02 AM local then every 90 min for 12h05m (9 runs), offset from the cloud's :17/:47 so the runs don't overlap. A partial run uses its own health gate (each requested source must return > 0) instead of `min_raw_total`. Overlap is the one way a job could be added twice (both read the sheet, then both append); if that ever matters, dedup inside `apps_script.gs` under its lock.
    ```powershell
    $proj = "<repo path>"; $name = "JobQueue Workday (PC)"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $proj -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$proj\run_workday_local.ps1`""
    $trigger = New-ScheduledTaskTrigger -Daily -At "6:02AM"
    $trigger.Repetition = (New-ScheduledTaskTrigger -Once -At "6:02AM" -RepetitionInterval (New-TimeSpan -Minutes 90) -RepetitionDuration (New-TimeSpan -Hours 12 -Minutes 5)).Repetition
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force
    ```
  - **`.env` loading:** `build_feed._load_dotenv` (stdlib) runs only under `if __name__ == "__main__"`, never inside `main()`. Tests call `main()` directly, and a real local `.env` with `SHEET_WEBHOOK_URL` would otherwise let a test write fake jobs into the real sheet. `tests/test_sheet.py` asserts `main()` doesn't read it.
  - **Adzuna** only produces jobs when `ADZUNA_APP_ID` / `ADZUNA_APP_KEY` exist as GitHub secrets (they were uploaded from the local `.env` on 2026-12-04; the local `.env` alone feeds only local runs). `USAJOBS_API_KEY` in `.env` returns 401 and isn't uploaded.
  - **Volume settings (Dec 2026, by the user's choice):** `days = 5` look-back, `min_match = 0.10`, `include_vendors = true`, `daily_cap = 0`. At 0.10 the match filter is effectively off: the lowest score seen across ~5,700 real jobs is 0.18, so the role / US / recency / exclusion checks do all the filtering, and "Use resume" still names the best-scoring resume. Don't read a low `Match` value in the sheet as a bug.
  - **Write path:** `sheet_sink.py` (stdlib `urllib`) POSTs `{secret, action: state|append, rows}` to the Apps Script web app (`SHEET_WEBHOOK_URL` + `SHEET_SECRET` secrets). Apps Script answers POST with a 302 to a GET URL, and urllib follows it. Any non-ok or non-JSON reply raises `SheetError` and the run exits 2. An HTML reply almost always means the deployment's access isn't "Anyone".
  - **Columns** are defined twice and must match: `sheet_sink.COLUMNS` and `HEADERS` in `apps_script.gs`. Status (col 1) and Notes are Muse's; the build never edits existing rows, it only appends.
  - **Formula injection:** cells starting with `= + - @` get a leading `'` (`sheet_sink._cell`). Job titles are third-party text.
  - Previously (Nov 2026) this published static HTML to a public `trxdarkop/job-feed` repo via `FEED_REPO_TOKEN`. That path failed 41/41 runs on a bad token and was retired. `--sink page --out DIR` still renders it for local preview, and the page tests still cover it.
  - Constraints:
    - Top-level imports in `build_feed.py` and all of `sheet_sink.py` stay stdlib-only, because `--check-budget` runs before `pip install` so capped-out runs cost seconds.
    - Never import `dashboard.py` from it (that pulls in Streamlit).
    - In page mode, every rendered field goes through `html.escape` and `safe_url` drops non-http(s) links.
    - Resume **filenames are never shown**, only labels from `[resume_labels]` (the filenames contain the user's name).
  - **H1B:** per-company stats are cached 30 days in `--state-dir/h1b.json`, looked up with `h1b_lookup._fetch_one`. That returns `None` when every year request fails (site down or blocked), versus an empty-but-real result. `None` is never cached in either the feed or the dashboard's `h1b_cache` table; previously an outage was cached as "no filings" for 30 days.
  - **Dashboard 📥 Feed Import** (`page_feed_import`) reads the sheet through the same `state` call (needs `SHEET_WEBHOOK_URL` / `SHEET_SECRET` in `.env`). Rows Muse marked Applied come pre-ticked. It upserts with `notify=False` so importing doesn't fire new-job webhooks, and never downgrades interview/offer/rejected.
  - **Workday:** `fetch_workday` reads each tenant's `jobFamilyGroup` facet per fetch and applies the tech-looking values (`_workday_tech_facets`). Keyword search can't replace this, because some tenants (NVIDIA) return search results by relevance, oldest-first. The unfiltered 240 newest at CVS were all pharmacy; what the filter dropped elsewhere was false positives ("Assistant Manager Front End"). `all_jobs: True` on a tenant opts out.
  - `filter.py`'s front-end pattern blocklists retail/finance jargon (coach, cashier, team leader, assistant manager, lending, ...). It uses a blocklist rather than requiring "engineer" nearby, which would drop real roles like "Frontend Software Engineering Intern".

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

- **Widths**: use `width="stretch"`, never `use_container_width=` (deprecated, slated for removal, and it printed a warning on every render). `requirements.txt` pins `streamlit>=1.63`, the first version verified with `width=` on every widget used here; tested on 1.63 and 1.67.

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

Tried on Render (free tier) first via `render.yaml`; moved to Streamlit Community Cloud (2026-11-02) because Render's free tier — **one shared vCPU, 512MB RAM**, confirmed via its own boot log ("Setting WEB_CONCURRENCY=1 based on available CPUs") — couldn't keep up: the full-size fetch (16 workers) OOM-crashed it mid-fetch, and even after cutting that to 4 workers, resume-match scoring alone (a plain CPU-bound loop, unrelated to fetching) took 5+ minutes and made the ENTIRE app unresponsive meanwhile — these free hosts run a single worker process, so one session's CPU-bound script blocks every other page and session too, not just its own tab. Both repo and Render service are still there if this needs revisiting (render.yaml, `branch: main`).

- **`LOW_RESOURCE_MODE=1`** (env var/secret) is the fix for any shared-CPU host: cuts fetch concurrency 16→4 workers and per-fetch job count 1000→250 (see the comment block above the "Fetch New Jobs" button in dashboard.py, and `aggregate()`'s docstring in aggregator.py for why `max_results`/`per_company_cap` don't help on their own — they only trim output, not fetch time). `RENDER` is auto-detected as a convenience; set `LOW_RESOURCE_MODE` explicitly on Streamlit Cloud or anywhere else. Leave unset locally.
- Cloud storage is **ephemeral** — `jobs.db` resets on app reboot/redeploy. Fetch repopulates it; tracker statuses set in the cloud do not survive a reboot and do not sync with the local DB.
- Resumes are committed to the (private) repo, so resume matching works in the cloud out of the box.
- API keys go in host env vars / secrets (same names as `.env`); Streamlit Community Cloud's secrets.toml values are also exposed as real env vars, so no code changes were needed to move hosts. `APP_PASSWORD` gates the public URL — unset it entirely to disable the gate rather than leaving a blank/forgotten value.
- If this moves to yet another host and still feels slow even with `LOW_RESOURCE_MODE=1`, that's a sign the host's CPU is the ceiling, not something left to fix in code — see the fetch/scoring cost breakdown above before spending more time chasing it there.

## Known Issues

- JobSpy (LinkedIn / Indeed / Glassdoor / ZipRecruiter) is blocked by those sites; it's removed from the default fetch (see fetcher.py note).
- Resume matcher uses keyword overlap unless sentence-transformers is installed — false negatives on acronyms.
- "Open in background tab" is browser-policy controlled. The synthetic Ctrl+Click trick works in Chrome / Edge / recent Firefox; older Firefox + Safari may still steal focus.
- `fetch_workable` is currently blocked by Workable's own anti-bot protection — every request gets a 429 challenge page, even a single isolated one with 0.7s+ spacing. This looks like an IP-reputation flag rather than a simple rate limit, so it may or may not clear on a different network (e.g. Render's). Do not try to defeat it by spoofing a browser User-Agent — that's bypassing their abuse protection, not fixing a bug. It fails gracefully (returns `[]` per company) and doesn't affect other sources.
- USAJobs returns HTTP 401 — the configured `USAJOBS_API_KEY` is being rejected. Needs a fresh key from https://developer.usajobs.gov/ (or confirm the existing one hasn't been revoked).
- `fetch_all_sources`'s `max_workers` was lowered from 32 → 16 (2026-11-02) after a real run showed 32 concurrent connections reliably causing `SSLEOFError` across the board — Workday/Ashby/Workable/SmartRecruiters/RemoteOK/We Work Remotely all came back with exactly zero jobs, not just degraded. Ashby/Workable/SmartRecruiters additionally got a per-host `Semaphore` (see `fetcher._HOST_LIMITS`) since they each fan dozens of companies onto one shared host. If you see a source mysteriously return 0 raw jobs again, suspect this class of bug first — test the fetcher function standalone (it'll likely work) before assuming the API changed.
