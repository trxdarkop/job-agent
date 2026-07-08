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

## Deploy (Streamlit Community Cloud)

1. Push this repo to GitHub (private is fine).
2. Go to https://share.streamlit.io → **Create app** → pick this repo.
3. Main file: `dashboard.py`. Deploy.
4. Optional: add `ADZUNA_APP_ID`, `ADZUNA_APP_KEY`, `USAJOBS_API_KEY`,
   `USAJOBS_USER_AGENT` under **App settings → Secrets**.

Note: cloud storage is ephemeral — click **Fetch New Jobs** after a restart.
The auto-apply agent is hidden in the cloud (it needs local Chrome on Windows).
