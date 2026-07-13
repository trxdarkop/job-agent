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
- **Auto-apply** (local Windows only) — Playwright agent that drives Chrome

## Run locally

```bash
pip install -r requirements.txt
python main.py fetch --days 5 --limit 50   # pull jobs into jobs.db
python main.py dashboard                   # http://localhost:8502
```

## Deploy (Render — free tier)

1. Go to https://render.com → sign in with GitHub (grant access to this repo).
2. **New + → Blueprint** → select `job-agent` — Render reads `render.yaml`
   and autofills everything (branch `cloud-deploy`, Streamlit start command).
   Or use **New + → Web Service** and set:
   - Build: `pip install -r requirements.txt`
   - Start: `streamlit run dashboard.py --server.port $PORT --server.address 0.0.0.0 --server.headless true`
3. Set the `APP_PASSWORD` env var — the URL is public; this gates the dashboard.
4. Optional env vars: `ADZUNA_APP_ID`, `ADZUNA_APP_KEY`, `USAJOBS_API_KEY`,
   `USAJOBS_USER_AGENT`.

Also works on Streamlit Community Cloud (main file `dashboard.py`, secrets in
App settings). Notes for any free host:
- Storage is ephemeral — click **Fetch New Jobs** after a restart/redeploy.
- Free instances sleep when idle; first load after a while takes ~30-60s.
- The auto-apply agent is hidden in the cloud (needs local Chrome on Windows).
