# Job Agent

Personal US-tech job search aggregator + application tracker. Pulls fresh listings
from ~16 sources (Greenhouse, Lever, Ashby, Workday, Workable, SmartRecruiters,
Amazon, RemoteOK, Adzuna, We Work Remotely, The Muse, USAJobs, Arbeitnow, Jobicy,
Remotive, Himalayas), filters to US software roles, stores everything in SQLite,
and serves a Streamlit dashboard with:

- **Browse** — filtered job cards with resume-match scoring, H1B sponsorship
  signals, company hiring-velocity tags, one-click Apply tracking
- **Vendors** — staffing/consulting postings with end-client hints
- **Tracker** — saved / applied / interview / rejected / offer pipeline
- **Analytics** — funnel, weekly application trend, salary insights, CSV/PDF export
- **Follow-Ups** — due-date reminders
- **Resumes** — upload up to 4 resumes; best match auto-selected per job

## Run locally

```bash
pip install -r requirements.txt
python main.py fetch --days 5 --limit 50   # pull jobs into jobs.db
python main.py dashboard                   # http://localhost:8502
```

## Daily job feed (for Muse / any browser agent)

A static page of **new jobs only**, rebuilt every 2 hours by GitHub Actions and
served from GitHub Pages: `https://trxdarkop.github.io/job-feed/`. Each job has
a plain Apply link, the resume to use, and whether it's a quick apply or needs
an account. Nothing runs on a web server, so it loads instantly and never sleeps.

- `index.html`: today's jobs, newest batch first. `latest.html`: just the
  last run's batch. `jobs.json`: same data, machine-readable. `feed.xml`: RSS,
  so you can subscribe in any reader or phone app. `archive/`: past days.
- Each job shows the match %, which resume to use, the skills it matched on,
  and whether it's quick apply (Greenhouse / Lever / Ashby, including boards
  embedded on company sites) or needs an account (Workday, iCIMS, ...).
- **Alerts:** add a `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`, or
  `WEBHOOK_URL` secret and each new batch posts there with a link to the feed.
- **H1B badge** on every job (frequent / active / some / past / none),
  using Labor Department filings from h1bdata.info, cached 30 days in the feed
  repo. Includes an "H1B sponsors only" filter. If the lookup fails, the badge
  is simply left off; it's never cached as "no sponsorship".
- **Done checkboxes** on the page to track what's been applied to (saved in
  that browser), plus a "Hide done" filter.
- **Track it in your dashboard:** the dashboard's **📥 Feed Import** page loads
  any day's feed. Tick what was applied to (or "Tick all"), and it adds those
  jobs to your tracker as applied. It never moves a job back from interview,
  offer, or rejected.
- **Never repeats a job.** Published jobs go into `seen.json` (by id and by
  company + title).
- **60 new jobs a day, filled early.** Once the day's cap is reached, the
  remaining runs that day stop in seconds without fetching.
- **Filters** (edit `feed_config.toml`, push, and the next run picks it up):
  clearance / US-citizen-only and Manager/Director roles excluded, vendor
  postings off, minimum match 0.5, at most 5 per company per day. The
  clearance check reads the **full** job description, not just the preview,
  because those requirements are usually buried further down.
- **Fails loudly.** If a fetch comes back suspiciously thin (fewer than 5,000
  raw postings, or Greenhouse returns 0), the run goes red and the current page
  stays up, instead of publishing an empty list as if it were real.
- Marking a job Applied in the dashboard doesn't reach the feed. The two are
  independent.

Preview locally (writes pages, changes no state):
```bash
python build_feed.py --out feed_out --dry-run
```

One-time setup:
1. Create a **public** repo `job-feed` (with a README). Under Settings → Pages,
   deploy from branch `main` / root.
2. Create a fine-grained token with access to **only** `job-feed`
   (Contents: read and write).
3. In this repo: Settings → Secrets and variables → Actions → add
   `FEED_REPO_TOKEN`. `ADZUNA_APP_ID` / `ADZUNA_APP_KEY` are optional.
4. Actions tab → "Job feed" → **Run workflow** to publish the first batch.

## Keeping the company list healthy

Companies switch hiring systems without notice. When they do, their old board
404s and quietly returns nothing. In November 2026, 427 of 583 boards had gone
dead this way, including DoorDash, Notion, Snowflake and Netflix. Re-check
every few months:

```bash
python audit_boards.py
```

It lists dead boards and, for each one, searches Greenhouse / Lever / Ashby
for where that company moved. It only reports; it never edits `sources.py`.

## Deploy (Streamlit Community Cloud — free tier)

1. Go to https://share.streamlit.io → sign in with GitHub (grant access to this repo).
2. **New app** → select `job-agent`, branch `main`, main file `dashboard.py`.
3. In **Advanced settings → Secrets**, paste (TOML format, all optional):
   ```toml
   APP_PASSWORD = "..."
   LOW_RESOURCE_MODE = "1"
   ADZUNA_APP_ID = "..."
   ADZUNA_APP_KEY = "..."
   USAJOBS_API_KEY = "..."
   USAJOBS_USER_AGENT = "..."
   ```
4. Deploy. Streamlit Cloud exposes secrets as real env vars, so no code
   changes are needed — same names as `.env`.

**Always set `LOW_RESOURCE_MODE=1` on any free-tier host.** A full-size fetch
(16 concurrent workers, 1000 jobs) was built for a real machine and crashed
Render's free tier outright; `LOW_RESOURCE_MODE` cuts that to 4 workers / 250
jobs. See CLAUDE.md's Deployment section for the full story if this still
feels slow on a given host — at some point it's that host's CPU, not something
left to fix in code.

Notes for any free host:
- Storage is ephemeral — click **Fetch New Jobs** after a restart/redeploy.
- Free instances sleep when idle; first load after a while takes ~30-60s.

### Alternative: Render

Also supported via `render.yaml` (`branch: main`) — **New + → Blueprint** on
render.com, same secrets as above via the Environment tab. This was the first
host tried; its free tier (one shared vCPU, 512MB RAM) is the reason
`LOW_RESOURCE_MODE` exists.
