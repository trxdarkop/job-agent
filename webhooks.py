"""
Webhook delivery for new-job alerts.

Configure via .env:
  WEBHOOK_URL=...          # generic JSON POST endpoint
  SLACK_WEBHOOK_URL=...    # Slack incoming-webhook URL
  DISCORD_WEBHOOK_URL=...  # Discord webhook URL

If any are set, upsert_jobs() fires a single batched notification per fetch.
Delivery happens on a daemon thread so SQLite ingestion never blocks on HTTP.
"""

import logging
import os
import threading
from datetime import datetime, timezone

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger(__name__)

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

HTTP_TIMEOUT = 8
MAX_JOBS_IN_BLAST = 20  # cap the embedded list — full set is still in DB


def _summarize(job: dict) -> str:
    co = job.get("company") or "?"
    title = job.get("title") or "?"
    loc = job.get("location") or ""
    src = (job.get("source") or "").title()
    parts = [f"*{title}* — {co}"]
    if loc:
        parts.append(loc)
    if src:
        parts.append(f"[{src}]")
    return "  ·  ".join(parts)


def _generic_payload(jobs: list[dict]) -> dict:
    return {
        "event": "new_jobs",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "count": len(jobs),
        "jobs": [
            {
                "id": j.get("id"),
                "title": j.get("title"),
                "company": j.get("company"),
                "location": j.get("location"),
                "source": j.get("source"),
                "apply_url": j.get("apply_url"),
                "posted_at": j.get("posted_at").isoformat() if hasattr(j.get("posted_at"), "isoformat") else j.get("posted_at"),
                "experience_level": j.get("experience_level"),
                "work_type": j.get("work_type"),
                "salary_min": j.get("salary_min"),
                "salary_max": j.get("salary_max"),
            }
            for j in jobs[:MAX_JOBS_IN_BLAST]
        ],
    }


def _slack_payload(jobs: list[dict], link: str | None = None) -> dict:
    header = f"🆕 *{len(jobs)} new job{'s' if len(jobs) != 1 else ''}*"
    if link:
        header += f" — <{link}|open the feed>"
    lines = [f"• <{j.get('apply_url', '#')}|{_summarize(j)}>" for j in jobs[:MAX_JOBS_IN_BLAST]]
    if len(jobs) > MAX_JOBS_IN_BLAST:
        lines.append(f"…and {len(jobs) - MAX_JOBS_IN_BLAST} more")
    return {"text": header + "\n" + "\n".join(lines)}


def _discord_payload(jobs: list[dict], link: str | None = None) -> dict:
    header = f"🆕 **{len(jobs)} new job{'s' if len(jobs) != 1 else ''}**"
    if link:
        header += f" — [open the feed]({link})"
    lines = [f"• [{_summarize(j)}]({j.get('apply_url', '#')})" for j in jobs[:MAX_JOBS_IN_BLAST]]
    if len(jobs) > MAX_JOBS_IN_BLAST:
        lines.append(f"…and {len(jobs) - MAX_JOBS_IN_BLAST} more")
    return {"content": header + "\n" + "\n".join(lines)}


def _post(url: str, payload: dict, label: str) -> None:
    try:
        resp = requests.post(url, json=payload, timeout=HTTP_TIMEOUT)
        if resp.status_code >= 400:
            logger.warning("Webhook %s returned %s: %s", label, resp.status_code, resp.text[:200])
    except Exception as e:
        logger.debug("Webhook %s failed: %s", label, e)


def _deliver(jobs: list[dict], link: str | None = None) -> None:
    if WEBHOOK_URL:
        payload = _generic_payload(jobs)
        if link:
            payload["feed_url"] = link
        _post(WEBHOOK_URL, payload, "generic")
    if SLACK_WEBHOOK_URL:
        _post(SLACK_WEBHOOK_URL, _slack_payload(jobs, link), "slack")
    if DISCORD_WEBHOOK_URL:
        _post(DISCORD_WEBHOOK_URL, _discord_payload(jobs, link), "discord")


def notify_new_jobs(jobs: list[dict], wait: bool = False, link: str | None = None) -> None:
    """
    Dispatch on a daemon thread. Pass wait=True from short-lived processes (the
    CI feed build) — a daemon thread is killed the moment the process exits.
    """
    if not jobs:
        return
    if not (WEBHOOK_URL or SLACK_WEBHOOK_URL or DISCORD_WEBHOOK_URL):
        return  # no destinations configured — skip silently
    t = threading.Thread(target=_deliver, args=(list(jobs), link), daemon=True)
    t.start()
    if wait:
        t.join(timeout=HTTP_TIMEOUT * 3 + 5)


def configured_targets() -> list[str]:
    """Used by the dashboard to display webhook status."""
    out = []
    if WEBHOOK_URL:
        out.append("generic")
    if SLACK_WEBHOOK_URL:
        out.append("slack")
    if DISCORD_WEBHOOK_URL:
        out.append("discord")
    return out
