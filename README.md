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
