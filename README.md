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

## Daily job sheet (for Muse / any browser agent)

GitHub Actions runs `build_feed.py` on GitHub's servers, so your computer can be
off. **Schedule: every 90 minutes from 6:17 AM to 7:47 PM US Eastern, 7 days a
week** (10 runs a day, about 900 of your 2,000 free Actions minutes a month).
Each run appends **new jobs only** to a private Google Sheet called "Job Queue",
and Muse can keep checking the sheet for new rows through the day.

The schedule lives in `.github/workflows/feed.yml` as UTC cron lines, which are
Eastern *Standard* Time. During daylight saving (mid-March to early November)
the same runs land an hour later on the Eastern clock, 7:17 AM to 8:47 PM.
`tests/test_feed.py` checks the lines against the window.

Columns: `Status | Apply link | Job title | Company | Use resume | Match |
Apply type | H1B | Location | Posted | Added (ET) | Notes | Job ID`

- **Status** starts blank, meaning to do. Muse sets Applied, Skipped or Failed
  from a dropdown, with any reason in Notes.
- **No daily limit.** Every new job that passes the filters is added
  (`daily_cap = 0` in `feed_config.toml`; set a number there to cap it).
  Each run looks back 5 days, so the first run after a settings change adds
  the backlog and later runs add only what's new.
- **Never repeats a job.** The sheet itself is the memory: anything already in
  it (by Job ID, or by company + title) is skipped.
- Within each batch, quick-apply jobs (Greenhouse / Lever / Ashby) come first,
  then the best match. "Account required" means sites like Workday.
- **H1B** shows past sponsorship from Labor Department filings (h1bdata.info,
  cached 30 days). It's history, not a promise.
- **Filters** live in `feed_config.toml`; push a change and the next run picks
  it up. Clearance / US-citizen-only and Manager/Director roles are excluded.
  Staffing-agency (vendor) postings are **included**, since many are W2
  contract roles. The minimum match is 10%, which in practice keeps everything
  that passes the role / US / date checks (the lowest score seen across ~5,700
  real jobs was 18%). At most 10 jobs per company per day.
- **Fails loudly.** A suspiciously thin fetch (fewer than 5,000 raw postings,
  or Greenhouse returns 0) fails the run and adds nothing, instead of filling
  the sheet with a skewed list.
- **Alerts (optional):** add a `SLACK_WEBHOOK_URL` or `DISCORD_WEBHOOK_URL`
  secret, and set `sheet_url` in `feed_config.toml` to put the sheet link in
  each alert.
- **Back into your tracker:** the dashboard's **📥 Feed Import** page reads
  the sheet. Rows Muse marked Applied come pre-ticked, and one click marks them
  applied in your tracker. It never moves a job back from interview, offer, or
  rejected.

**What to tell Muse:**
> Open my "Job Queue" Google Sheet, tab Jobs. Go top to bottom through rows
> where Status is empty. For each one, open the Apply link and apply using the
> resume named in "Use resume". Then set Status to Applied, or to Skipped or
> Failed with a short reason in Notes.

Muse needs the resume files to match those names. `feed_config.toml`
`[resume_labels]` maps each label to a file, for example "Backend" is
`Nandu Backend Developer.pdf`.

### One-time setup (~10 minutes)
1. Create a Google Sheet named **Job Queue**.
2. Open **Extensions → Apps Script**, delete the sample code, and paste in
   [`sheet/apps_script.gs`](sheet/apps_script.gs). Save it.
3. In Apps Script, open **Project Settings** (gear icon) → **Script
   properties** → **Add script property**. Set the name to `FEED_SECRET` and the
   value to a long random string, for example from a password manager.
4. Click **Deploy → New deployment**, pick the **Web app** type, set Execute as
   **Me** and Who has access to **Anyone**, then **Deploy**. Google will ask you
   to authorize and say the app isn't verified. Click **Advanced → Go to
   (project name)**; it's your own script. Copy the **Web app URL** (it ends in
   `/exec`).
   - "Anyone" only means anyone can *call* the URL. Without the secret it reads
     and writes nothing, and the sheet itself stays private to you.
5. In this repo: **Settings → Secrets and variables → Actions** → add
   `SHEET_WEBHOOK_URL` (the URL) and `SHEET_SECRET` (the same random string).
6. Open the **Actions** tab → **Job feed** → **Run workflow** to add the first
   batch. The header row and Status dropdown are created automatically.

If you edit `apps_script.gs` later, the change only takes effect after
**Deploy → Manage deployments → edit → Version: New version**.

Try it locally without writing anything (needs the two values in `.env`):
```bash
python build_feed.py --sink sheet --dry-run
```
`python build_feed.py --sink page --out feed_out --dry-run` still writes the
old static HTML preview.

### Staffing agencies (W2 contract roles)

`staffing_sources.py` reads three agencies that publish their jobs openly:
Robert Half, Experis and Dexian. It follows each site's `robots.txt` and
sitemap, keeps tech-looking job URLs from the last 5 days, and reads the
JobPosting data on each page. Pages already read are cached in
`.feed_state/staffing_cache.json` for 10 days, so only new jobs are downloaded.
The first run reads ~250 pages (about 3 minutes); later runs are quick.

- Staffing jobs are exempt from the per-company cap (each listing is a
  different client).
- To add an agency, add an entry to `FIRMS` in `staffing_sources.py`
  (base URL, job path prefix, how to get a title slug from the URL).
- Checked and not usable: Randstad (sitemap lists search pages), TEKsystems and
  Artech (no job URLs in sitemaps). Most others sit behind Bullhorn portals with
  no public feed.
- If a firm blocks GitHub's servers, add `staffing` to `--sources` in
  `run_workday_local.ps1` so the PC fetches it instead.

### Workday jobs come from your PC, not GitHub

Workday answers GitHub's servers with HTTP 429 (a block on GitHub's shared IP
addresses), so the cloud run gets almost no Workday jobs (about 40 of ~8,000).
Your own internet connection isn't blocked. A Windows scheduled task,
**JobQueue Workday (PC)**, runs `run_workday_local.ps1` at 6:02 AM and every 90
minutes after that (9 runs, until 6:02 PM local time). It fetches only Workday
and adds the new jobs to the same sheet. The sheet is the shared memory, so
nothing is added twice.

- It only runs while the PC is on and you're signed in. If the PC was asleep, it
  catches up when it wakes. Nothing is lost, because each run looks back 5 days.
- It needs `SHEET_WEBHOOK_URL` and `SHEET_SECRET` in `.env` (gitignored).
- Log: `.feed_state\local_workday.log`. A failed run ends with a non-zero
  `exit code`, and a blocked Workday makes it fail rather than add nothing quietly.
- Run it now: `Start-ScheduledTask -TaskName "JobQueue Workday (PC)"`
- Remove it: `Unregister-ScheduledTask -TaskName "JobQueue Workday (PC)" -Confirm:$false`
- Re-create it on another PC: see the `Register-ScheduledTask` block in
  CLAUDE.md. Its times are offset from the cloud runs (6:17, 7:47, ... Eastern)
  so the two never run at the same moment.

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
