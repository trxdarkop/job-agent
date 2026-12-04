"""Fetch, filter and score new jobs, then append them to the Job Queue Google Sheet Muse works through (or write a static preview page)."""

# Top-level imports are stdlib only: `--check-budget` runs in CI before
# `pip install`, so a run that has nothing to do costs seconds, not minutes.
import argparse
import html
import json
import os
import re
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:
    _ET = timezone(timedelta(hours=-5))

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "feed_config.toml"
SEEN_RETENTION_DAYS = 60

DEFAULTS = {
    "days": 3,
    "daily_cap": 60,
    "min_match": 0.5,
    "per_company_max": 5,
    "include_vendors": False,
    "min_raw_total": 5000,
    "required_sources": ["greenhouse"],
    "exclude_clearance": [],
    "exclude_manager_titles": [],
    "resume_labels": {},
}

EASY_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com")
ACCOUNT_HOSTS = ("myworkdayjobs.com", "amazon.jobs", "icims.com", "taleo.net",
                 "successfactors.com", "oraclecloud.com", "brassring.com")
EASE_RANK = {"easy": 0, "unknown": 1, "account": 2}
EASE_LABEL = {"easy": "Quick apply", "unknown": "External site", "account": "Account required"}

H1B_TTL_DAYS = 30
H1B_LABEL = {"heavy": "Frequent H1B sponsor", "active": "Active H1B sponsor",
             "moderate": "Some H1B sponsorship", "historical": "Sponsored H1B in the past",
             "rare": "Rare H1B sponsor", "none": "No H1B filings found"}
H1B_SPONSOR_CLASSES = {"heavy", "active", "moderate"}


def now_et() -> datetime:
    return datetime.now(_ET)


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULTS)
    if path and Path(path).exists():
        with open(path, "rb") as f:
            cfg.update(tomllib.load(f))
    cfg["_clearance_re"] = [re.compile(p, re.I) for p in cfg["exclude_clearance"]]
    cfg["_manager_re"] = [re.compile(p, re.I) for p in cfg["exclude_manager_titles"]]
    return cfg


# ── state ────────────────────────────────────────────────────────────────────

def load_today(out: Path, today: str) -> list[dict]:
    p = out / "jobs.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    return data.get("jobs", []) if data.get("date") == today else []


def load_seen(out: Path) -> dict:
    p = out / "seen.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {"ids": dict(data.get("ids", {})), "keys": dict(data.get("keys", {}))}
    except Exception:
        return {"ids": {}, "keys": {}}


def prune_seen(seen: dict, today: str, keep_days: int = SEEN_RETENTION_DAYS) -> None:
    cutoff = (datetime.fromisoformat(today) - timedelta(days=keep_days)).date().isoformat()
    for bucket in ("ids", "keys"):
        seen[bucket] = {k: d for k, d in seen[bucket].items() if d >= cutoff}


def load_h1b(out: Path) -> dict:
    try:
        return json.loads((out / "h1b.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def refresh_h1b(cache: dict, companies: list[str], today: str, lookup, classify,
                workers: int = 2) -> tuple[int, int]:
    """
    Look up companies missing from the cache or older than H1B_TTL_DAYS.
    `lookup(company)` returns stats, or None when the site couldn't be reached;
    None is never cached, so an outage can't mark a sponsor as "no filings".
    Returns (looked_up, failed).
    """
    from concurrent.futures import ThreadPoolExecutor
    cutoff = (datetime.fromisoformat(today) - timedelta(days=H1B_TTL_DAYS)).date().isoformat()
    stale = [c for c in dict.fromkeys(companies) if c and (cache.get(c) or {}).get("fetched", "") < cutoff]
    if not stale:
        return 0, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lookup, stale))
    failed = 0
    year = int(today[:4])
    for company, stats in zip(stale, results):
        if stats is None:
            failed += 1
            continue
        by_year = stats.get("by_year") or {}
        recent = sum(int(v) for k, v in by_year.items() if int(k) >= year - 1)
        cache[company] = {"class": classify(stats), "total": int(stats.get("total") or 0),
                          "recent": recent, "fetched": today}
    return len(stale), failed


def annotate_h1b(records: list[dict], cache: dict) -> None:
    for r in records:
        entry = cache.get(r.get("company") or "")
        if entry:
            r["h1b"] = entry["class"]
            r["h1b_recent"] = entry.get("recent", 0)


def job_key(job: dict) -> str:
    # Same company normalization the fetch-time dedup uses ("Twilio Inc." ==
    # "twilio"), so a posting re-listed under a slightly different name stays seen.
    from aggregator import _norm_company
    title = re.sub(r"\s+", " ", (job.get("title") or "").strip().lower())
    return f"{_norm_company(job.get('company') or '')}|{title}"


UNLIMITED = 10**9


def remaining_budget(published_today: int, cap: int) -> int:
    """cap <= 0 means no daily limit: every new matching job is added."""
    if cap <= 0:
        return UNLIMITED
    return max(0, cap - published_today)


def _today_label(n: int, cap: int) -> str:
    return f"{n} today" if cap <= 0 else f"{n}/{cap} today"


# ── filters ──────────────────────────────────────────────────────────────────

def exclusion_reason(job: dict, cfg: dict) -> str | None:
    title = job.get("title") or ""
    body = job.get("description_full") or job.get("description_snippet") or ""
    text = f"{title} {body}"
    if any(rx.search(text) for rx in cfg["_clearance_re"]):
        return "clearance/citizenship"
    if any(rx.search(title) for rx in cfg["_manager_re"]):
        return "manager/director"
    if not cfg["include_vendors"] and int(job.get("is_vendor") or 0) == 1:
        return "vendor"
    return None


def safe_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        p = urlparse(url.strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return url.strip()


def apply_ease(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in EASY_HOSTS):
        return "easy"
    # Greenhouse / Ashby boards embedded on a company's own careers page
    # (stripe.com/jobs/...?gh_jid=123) are the same guest-apply form.
    if re.search(r"(^|&)(gh_jid|ashby_jid)=", parsed.query or ""):
        return "easy"
    if any(host == h or host.endswith("." + h) for h in ACCOUNT_HOSTS):
        return "account"
    return "unknown"


def resume_label(filename: str, overrides: dict) -> str:
    if filename in overrides:
        return overrides[filename]
    tokens = set(re.split(r"[^a-z]+", filename.lower()))
    if tokens & {"ai", "python", "ml"}:
        return "AI / Python"
    if "backend" in tokens:
        return "Backend"
    if "frontend" in tokens:
        return "Frontend"
    if "senior" in tokens:
        return "Senior Full Stack"
    if {"full", "stack"} <= tokens or "fullstack" in tokens:
        return "Full Stack"
    return "General"


def health_check(meta: dict, cfg: dict) -> tuple[bool, list[str], list[str]]:
    problems, warnings = [], []
    raw_total = meta.get("raw_total", 0)
    counts = meta.get("raw_counts", {}) or {}
    if raw_total < cfg["min_raw_total"]:
        problems.append(f"Fetch returned only {raw_total} raw jobs (expected >= {cfg['min_raw_total']}).")
    for src in cfg["required_sources"]:
        if counts.get(src, 0) == 0:
            problems.append(f"Required source '{src}' returned 0 jobs.")
    for src, n in counts.items():
        if n == 0 and src not in cfg["required_sources"]:
            warnings.append(f"Source '{src}' returned 0 jobs.")
    return not problems, problems, warnings


# ── selection ────────────────────────────────────────────────────────────────

def _posted_ts(job: dict) -> float:
    v = job.get("posted_at")
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except Exception:
            return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def select_jobs(candidates: list[dict], seen: dict, today_jobs: list[dict], cfg: dict,
                budget: int, score_fn) -> tuple[list[dict], dict]:
    """Returns (picked, stats). Each picked item is {job, url, ease, resume, score}."""
    stats = {"candidates": len(candidates), "excluded": {}, "already_seen": 0,
             "bad_url": 0, "below_min_match": 0, "company_cap": 0, "over_budget": 0}
    pool = []
    seen_now: set[str] = set()
    ids_now: set[str] = set()
    for job in candidates:
        reason = exclusion_reason(job, cfg)
        if reason:
            stats["excluded"][reason] = stats["excluded"].get(reason, 0) + 1
            continue
        key = job_key(job)
        # Job ID is the primary key in the sheet's dedup and in the dashboard
        # tracker (INSERT OR IGNORE). Two postings can share an ID but differ in
        # title: Workday derives it from the requisition number, so one requisition
        # listed under two titles collides. Skip the second within a batch.
        if (job.get("id") in seen["ids"] or key in seen["keys"] or key in seen_now
                or job.get("id") in ids_now):
            stats["already_seen"] += 1
            continue
        url = safe_url(job.get("apply_url"))
        if not url:
            stats["bad_url"] += 1
            continue
        res = score_fn(job)
        resume, score = res[0], res[1]
        if score < cfg["min_match"]:
            stats["below_min_match"] += 1
            continue
        seen_now.add(key)
        ids_now.add(job.get("id"))
        pool.append({"job": job, "url": url, "ease": apply_ease(url),
                     "resume": resume, "score": score,
                     "skills": list(res[2]) if len(res) > 2 else []})

    pool.sort(key=lambda p: (EASE_RANK[p["ease"]], -p["score"], -_posted_ts(p["job"])))

    per_company: dict[str, int] = {}
    for r in today_jobs:
        c = (r.get("company") or "").lower()
        per_company[c] = per_company.get(c, 0) + 1

    picked = []
    for p in pool:
        c = (p["job"].get("company") or "").lower()
        # Staffing firms list many different clients' roles, so the "one employer
        # flooding the queue" cap does not apply to them.
        if p["job"].get("source") != "staffing" and per_company.get(c, 0) >= cfg["per_company_max"]:
            stats["company_cap"] += 1
            continue
        if len(picked) >= budget:
            stats["over_budget"] += 1
            continue
        per_company[c] = per_company.get(c, 0) + 1
        picked.append(p)
    stats["picked"] = len(picked)
    return picked, stats


def to_record(p: dict, labels: dict, added_at: str) -> dict:
    job = p["job"]
    posted = job.get("posted_at")
    return {
        "id": job.get("id"),
        "title": job.get("title") or "",
        "company": job.get("company") or "",
        "location": job.get("location") or "",
        "work_type": job.get("work_type") or "",
        "experience_level": job.get("experience_level") or "",
        "posted_at": posted.isoformat() if isinstance(posted, datetime) else (posted or ""),
        "salary_min": job.get("salary_min"),
        "salary_max": job.get("salary_max"),
        "source": job.get("source") or "",
        "apply_url": p["url"],
        "apply_ease": p["ease"],
        "match": round(float(p["score"]), 3),
        "use_resume": resume_label(p["resume"], labels),
        "matched_skills": p.get("skills", [])[:6],
        "snippet": job.get("description_snippet") or "",
        "added_at": added_at,
    }


# ── rendering ────────────────────────────────────────────────────────────────

def _rel_age(iso: str, now: datetime) -> str:
    ts = _posted_ts({"posted_at": iso})
    if not ts:
        return ""
    hours = int((now.timestamp() - ts) // 3600)
    if hours < 1:
        return "just now"
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _salary(r: dict) -> str:
    lo, hi = r.get("salary_min"), r.get("salary_max")
    if not lo or not hi:
        return ""
    return f"${lo // 1000}k" if lo == hi else f"${lo // 1000}k–${hi // 1000}k"


def _batch_label(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso).astimezone(_ET)
        return dt.strftime("%-I:%M %p ET") if os.name != "nt" else dt.strftime("%I:%M %p ET").lstrip("0")
    except Exception:
        return iso


def _job_html(i: int, r: dict, now: datetime) -> str | None:
    e = html.escape
    url = safe_url(r.get("apply_url"))
    if not url:
        return None
    ease = r.get("apply_ease", "unknown")
    meta_bits = [b for b in (r.get("location"), r.get("work_type"),
                             _rel_age(r.get("posted_at", ""), now), _salary(r)) if b]
    remote = "1" if (r.get("work_type") == "Remote") else "0"
    search = e(f"{r['title']} {r['company']} {r.get('location', '')}".lower(), quote=True)
    snippet = r.get("snippet") or ""
    details = (f'<details><summary>Description</summary><p>{e(snippet)}</p></details>'
               if snippet else "")
    skills = r.get("matched_skills") or []
    skills_html = (f'<div class="skills">Matches your resume on: {e(", ".join(skills))}</div>'
                   if skills else "")
    h1b = r.get("h1b")
    h1b_html = ""
    if h1b in H1B_LABEL:
        recent = r.get("h1b_recent") or 0
        count = f" · {recent:,} filings, last 2 yrs" if recent else ""
        h1b_html = f'<span class="tag h1b h1b-{e(h1b)}">{e(H1B_LABEL[h1b])}{e(count)}</span>'
    sponsor = "1" if h1b in H1B_SPONSOR_CLASSES else "0"
    jid = e(str(r.get("id") or ""), quote=True)
    return f"""<li class="job" data-id="{jid}" data-ease="{e(ease)}" data-match="{r['match']:.3f}" data-remote="{remote}" data-h1b="{sponsor}" data-search="{search}">
  <div class="job-main">
    <span class="num">{i}</span>
    <div class="job-text">
      <h3>{e(r['title'])}</h3>
      <div class="company">{e(r['company'])}</div>
      <div class="meta">{' · '.join(e(b) for b in meta_bits)}</div>
      <div class="tags">
        <span class="tag match">Match {round(r['match'] * 100)}%</span>
        <span class="tag resume">Use resume: <b>{e(r['use_resume'])}</b></span>
        <span class="tag ease ease-{e(ease)}">{e(EASE_LABEL.get(ease, ease))}</span>
        {h1b_html}
      </div>
      {skills_html}
      {details}
    </div>
    <div class="actions">
      <a class="apply" href="{e(url, quote=True)}" target="_blank" rel="noopener noreferrer">Apply</a>
      <label class="done-toggle" hidden><input type="checkbox" class="done-box"> Done</label>
    </div>
  </div>
</li>"""


_CSS = """
:root{--bg:#f6f7fb;--card:#fff;--fg:#14172b;--muted:#5b6078;--line:#e3e5ef;--accent:#5b4bdb;--accent-fg:#fff;
--easy:#11845b;--acct:#b45309;--unk:#5b6078}
@media (prefers-color-scheme:dark){:root{--bg:#0f1120;--card:#171a2e;--fg:#e8e9f3;--muted:#9aa0bd;--line:#272b45;
--accent:#8b7cff;--accent-fg:#0f1120;--easy:#34d399;--acct:#fbbf24;--unk:#9aa0bd}}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:1.6rem;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 16px}
.how{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:0 0 16px}
.how p{margin:4px 0}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px;align-items:center}
.filters input,.filters select{font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--fg)}.filters input[type=search]{flex:1;min-width:180px}
.batch{font-size:.85rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;margin:20px 0 8px}
ol{list-style:none;margin:0;padding:0}
.job{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:0 0 10px}
.job-main{display:flex;gap:12px;align-items:flex-start}.num{color:var(--muted);min-width:1.8em;padding-top:2px}
.job-text{flex:1;min-width:0}h3{font-size:1.02rem;margin:0}.company{font-weight:600}
.meta{color:var(--muted);font-size:.9rem}.tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.tag{font-size:.8rem;border:1px solid var(--line);border-radius:999px;padding:1px 9px}
.ease-easy{color:var(--easy);border-color:currentColor}.ease-account{color:var(--acct);border-color:currentColor}
.ease-unknown{color:var(--unk)}.skills{font-size:.85rem;color:var(--muted);margin-top:4px}details{margin-top:6px;font-size:.9rem;color:var(--muted)}
.h1b-heavy,.h1b-active{color:var(--easy);border-color:currentColor}.h1b-none{color:var(--muted)}
.actions{display:flex;flex-direction:column;gap:6px;align-items:center;align-self:center}
.apply{background:var(--accent);color:var(--accent-fg);text-decoration:none;font-weight:600;
padding:8px 18px;border-radius:8px;white-space:nowrap}
.done-toggle{font-size:.8rem;color:var(--muted);cursor:pointer;white-space:nowrap}
.job.is-done{opacity:.5}.job.is-done h3{text-decoration:line-through}
.apply:focus-visible,.filters :focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:10px;padding:24px;text-align:center;color:var(--muted)}
footer{margin-top:32px;color:var(--muted);font-size:.85rem}footer a{color:var(--accent)}
@media (max-width:560px){.job-main{flex-wrap:wrap}.actions{width:100%}.apply{width:100%;text-align:center}}
"""

# Progressive enhancement only: every job and Apply link is in the HTML without
# JS. "Done" marks live in this browser's localStorage, so they're per browser
# and best-effort — storage can be blocked, and every access is wrapped.
_JS = """
(function(){var KEY='jobfeed-done-v1',done={};
function load(){try{done=JSON.parse(localStorage.getItem(KEY)||'{}')||{};}catch(e){done={};}}
function save(){try{localStorage.setItem(KEY,JSON.stringify(done));}catch(e){}}
load();
var items=[].slice.call(document.querySelectorAll('.job'));
items.forEach(function(li){var box=li.querySelector('.done-box'),lab=li.querySelector('.done-toggle');
if(!box)return;lab.hidden=false;box.checked=!!done[li.dataset.id];li.classList.toggle('is-done',box.checked);
box.addEventListener('change',function(){if(box.checked){done[li.dataset.id]=Date.now();}else{delete done[li.dataset.id];}
li.classList.toggle('is-done',box.checked);save();if(window.__runFilters)window.__runFilters();});});
var f=document.getElementById('filters');if(!f)return;f.hidden=false;
var q=document.getElementById('q'),ez=document.getElementById('ease'),mm=document.getElementById('minm'),
rm=document.getElementById('remote'),hb=document.getElementById('h1b'),hd=document.getElementById('hidedone'),
cnt=document.getElementById('count');
function run(){var s=q.value.trim().toLowerCase(),e=ez.value,m=parseFloat(mm.value),n=0,d=0;
items.forEach(function(li){var isDone=li.classList.contains('is-done');if(isDone)d++;
var ok=(!s||li.dataset.search.indexOf(s)>-1)&&(!e||li.dataset.ease===e)&&(parseFloat(li.dataset.match)>=m)&&
(!rm.checked||li.dataset.remote==='1')&&(!hb.checked||li.dataset.h1b==='1')&&(!hd.checked||!isDone);
li.hidden=!ok;if(ok)n++;});cnt.textContent=n+' shown · '+d+' done';}
window.__runFilters=run;
[q,ez,mm,rm,hb,hd].forEach(function(el){el.addEventListener('input',run);el.addEventListener('change',run);});run();})();
"""


def render_page(*, heading: str, sub: str, jobs: list[dict], now: datetime,
                updated_label: str, nav: str, empty_msg: str) -> str:
    e = html.escape
    batches: dict[str, list[dict]] = {}
    for r in jobs:
        batches.setdefault(r.get("added_at", ""), []).append(r)
    parts, i = [], 1
    for added_at in sorted(batches, reverse=True):
        parts.append(f'<h2 class="batch">Added {e(_batch_label(added_at))}</h2><ol>')
        for r in batches[added_at]:
            item = _job_html(i, r, now)
            if item:
                parts.append(item)
                i += 1
        parts.append("</ol>")
    body = "\n".join(parts) if jobs else f'<div class="empty">{e(empty_msg)}</div>'
    filters = """<div class="filters" id="filters" hidden>
  <input type="search" id="q" placeholder="Filter by title, company, location" aria-label="Filter jobs">
  <select id="ease" aria-label="Apply type"><option value="">Any apply type</option>
    <option value="easy">Quick apply</option><option value="unknown">External site</option>
    <option value="account">Account required</option></select>
  <select id="minm" aria-label="Minimum match"><option value="0">Any match</option>
    <option value="0.6">60%+</option><option value="0.7">70%+</option></select>
  <label><input type="checkbox" id="remote"> Remote only</label>
  <label><input type="checkbox" id="h1b"> H1B sponsors only</label>
  <label><input type="checkbox" id="hidedone"> Hide done</label>
  <span id="count" class="sub"></span>
</div>""" if jobs else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{e(heading)}</title><style>{_CSS}</style></head>
<body><main>
<h1>{e(heading)}</h1>
<p class="sub">{e(sub)}</p>
<section class="how" aria-label="How to use this page">
  <p><b>How to use:</b> work top to bottom. For each job, open <b>Apply</b> and submit using the resume named under <b>Use resume</b>.</p>
  <p>Jobs marked <b>Account required</b> need a login on that site. Every job is listed only once; new ones are added through the day.</p>
</section>
{filters}
{body}
<footer>Updated {e(updated_label)} · {nav}</footer>
</main><script>{_JS}</script></body></html>
"""


def render_archive_index(dates: list[str]) -> str:
    e = html.escape
    items = "".join(f'<li><a href="{e(d)}.html">{e(d)}</a></li>' for d in sorted(dates, reverse=True))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>Job feed archive</title><style>{_CSS}</style></head><body><main>
<h1>Archive</h1><p class="sub"><a href="../index.html">Back to today</a></p><ol class="archive">{items}</ol>
</main></body></html>"""


def render_rss(jobs: list[dict], feed_url: str, now: datetime) -> str:
    from email.utils import format_datetime
    e = html.escape
    items = []
    for r in sorted(jobs, key=lambda r: r.get("added_at", ""), reverse=True):
        url = safe_url(r.get("apply_url"))
        if not url:
            continue
        try:
            pub = format_datetime(datetime.fromisoformat(r["added_at"]))
        except Exception:
            pub = format_datetime(now)
        desc = " · ".join(b for b in (r.get("location"), f"Use resume: {r.get('use_resume', '')}",
                                      EASE_LABEL.get(r.get("apply_ease"), "")) if b)
        items.append(
            f"<item><title>{e(r['title'])} — {e(r['company'])} ({round(r['match'] * 100)}%)</title>"
            f"<link>{e(url)}</link><guid isPermaLink=\"false\">{e(str(r.get('id')))}</guid>"
            f"<pubDate>{pub}</pubDate><description>{e(desc)}</description></item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            f"<title>New jobs</title><link>{e(feed_url or '')}</link>"
            f"<description>New job matches, refreshed every 2 hours</description>"
            f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>{''.join(items)}</channel></rss>\n")


def write_outputs(out: Path, *, today: str, today_jobs: list[dict], batch: list[dict],
                  now: datetime, cfg: dict, seen: dict | None, h1b: dict | None = None) -> None:
    updated = _batch_label(now.isoformat())
    n = len(today_jobs)
    base_nav = ('<a href="latest.html">Latest batch</a> · <a href="archive/index.html">Archive</a> · '
                '<a href="feed.xml">RSS</a> · <a href="jobs.json">jobs.json</a>')
    index = render_page(
        heading=f"New jobs — {today}",
        sub=(f"{n} for today" if cfg["daily_cap"] <= 0 else f"{n} of {cfg['daily_cap']} for today")
            + " · sorted quick-apply first, then best match",
        jobs=today_jobs, now=now, updated_label=updated, nav=base_nav,
        empty_msg="No new jobs yet today. The next refresh runs within two hours.")
    latest = render_page(
        heading="Latest batch",
        sub=f"Jobs added in the most recent run ({updated})",
        jobs=batch, now=now, updated_label=updated,
        nav='<a href="index.html">All of today</a> · <a href="archive/index.html">Archive</a>',
        empty_msg="The last run found no new jobs that passed the filters.")
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(index, encoding="utf-8")
    (out / "latest.html").write_text(latest, encoding="utf-8")
    (out / "feed.xml").write_text(render_rss(today_jobs, cfg.get("feed_url", ""), now), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    arch = out / "archive"
    arch.mkdir(exist_ok=True)
    (arch / f"{today}.html").write_text(index.replace('href="latest.html"', 'href="../latest.html"')
                                        .replace('href="archive/index.html"', 'href="index.html"')
                                        .replace('href="jobs.json"', 'href="../jobs.json"')
                                        .replace('href="feed.xml"', 'href="../feed.xml"'),
                                        encoding="utf-8")
    if seen is not None:
        payload = json.dumps({
            "date": today, "updated_at": now.isoformat(timespec="seconds"),
            "daily_cap": cfg["daily_cap"], "count": n, "jobs": today_jobs,
        }, indent=1)
        (out / "jobs.json").write_text(payload, encoding="utf-8")
        # Per-day JSON so the dashboard's Feed Import page can pull any past day.
        (arch / f"{today}.json").write_text(payload, encoding="utf-8")
        (out / "seen.json").write_text(json.dumps(seen, indent=0, sort_keys=True), encoding="utf-8")
        if h1b is not None:
            (out / "h1b.json").write_text(json.dumps(h1b, indent=0, sort_keys=True), encoding="utf-8")
    # Keep the feed repo from growing forever: archive days past retention go.
    cutoff = (datetime.fromisoformat(today) - timedelta(days=SEEN_RETENTION_DAYS)).date().isoformat()
    for p in arch.glob("????-??-??.*"):
        if p.stem < cutoff:
            p.unlink()
    dates = sorted({p.stem for p in arch.glob("????-??-??.html")}, reverse=True)
    (arch / "index.html").write_text(render_archive_index(dates), encoding="utf-8")
    (arch / "index.json").write_text(json.dumps({"dates": dates}), encoding="utf-8")


# ── main ─────────────────────────────────────────────────────────────────────

def _emit_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")
    print(f"{name}={value}")


def sheet_state_to_seen(rows: list[dict], today: str) -> tuple[dict, list[dict]]:
    """
    The sheet is the memory: every row ever added is "seen" (by Job ID and by
    normalized company|title), and rows whose Added date is today count toward
    the daily cap and the per-company cap.
    """
    seen = {"ids": {}, "keys": {}}
    for r in rows:
        if r.get("id"):
            seen["ids"][r["id"]] = today
        if r.get("company") or r.get("title"):
            seen["keys"][job_key(r)] = today
    return seen, sheet_rows_today(rows, today)


def sheet_rows_today(rows: list[dict], today: str) -> list[dict]:
    # Stdlib only (used by --check-budget before deps are installed).
    return [r for r in rows if str(r.get("added") or "").startswith(today)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sink", choices=["sheet", "page"],
                    default="sheet" if os.environ.get("SHEET_WEBHOOK_URL") else "page",
                    help="sheet: append to the Job Queue Google Sheet (default when SHEET_WEBHOOK_URL "
                         "is set). page: write static HTML into --out (local preview).")
    ap.add_argument("--out", help="Page sink: output directory")
    ap.add_argument("--state-dir", help="Where the H1B cache lives (sheet sink default: .feed_state)")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--check-budget", action="store_true",
                    help="Only report whether today's cap is already reached (stdlib only)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Fetch and select, but write nothing (sheet: print the rows instead)")
    ap.add_argument("--sources",
                    help="Comma-separated sources to fetch (e.g. workday). Default: all. Used by the "
                         "PC-side task for sources GitHub's servers are blocked from.")
    args = ap.parse_args(argv)
    only_sources = {s.strip().lower() for s in (args.sources or "").split(",") if s.strip()}

    cfg = load_config(Path(args.config))
    now = now_et()
    today = now.date().isoformat()

    sheet_rows: list[dict] = []
    if args.sink == "sheet":
        import sheet_sink
        url, secret = os.environ.get("SHEET_WEBHOOK_URL", ""), os.environ.get("SHEET_SECRET", "")
        if not url or not secret:
            print("::error::SHEET_WEBHOOK_URL and SHEET_SECRET must both be set for --sink sheet.")
            return 2
        try:
            sheet_rows = sheet_sink.fetch_state(url, secret)
        except sheet_sink.SheetError as e:
            print(f"::error::{e}")
            return 2
        today_jobs = sheet_rows_today(sheet_rows, today)
        state_dir = Path(args.state_dir or ".feed_state")
        out = None
    else:
        if not args.out:
            ap.error("--out is required for --sink page")
        out = Path(args.out)
        state_dir = Path(args.state_dir) if args.state_dir else out
        today_jobs = load_today(out, today)
    budget = remaining_budget(len(today_jobs), cfg["daily_cap"])

    if args.check_budget:
        _emit_output("skip", "true" if budget <= 0 else "false")
        return 0
    if budget <= 0:
        print(f"Daily cap of {cfg['daily_cap']} already reached for {today}; nothing to do.")
        return 0

    sys.path.insert(0, str(ROOT))
    import fetcher
    fetcher.KEEP_FULL_TEXT = True
    fetcher.STATE_DIR = state_dir   # the staffing reader caches the pages it has read here
    from aggregator import aggregate
    from resume_matcher import _extract_skills, _resume_features, load_resumes, match_resumes

    jobs, meta = aggregate(max_results=5000, days=cfg["days"], sources=only_sources or None)
    print(f"Fetched raw={meta['raw_total']} filtered={meta['filtered']} deduped={meta['deduped']}")
    print(f"Per source: {meta['raw_counts']}")
    gate_cfg = cfg
    if only_sources:
        # A partial run can't be judged by the whole-fetch thresholds. Instead each
        # requested source must return something, or the run fails loudly.
        unknown = only_sources - set(meta["raw_counts"])
        if unknown:
            print(f"::error::Unknown source(s): {', '.join(sorted(unknown))}")
            return 2
        gate_cfg = dict(cfg, min_raw_total=0, required_sources=sorted(only_sources))
        meta = dict(meta, raw_counts={k: v for k, v in meta["raw_counts"].items() if k in only_sources})
    ok, problems, warnings = health_check(meta, gate_cfg)
    for w in warnings:
        print(f"::warning::{w}")
    if not ok:
        for p in problems:
            print(f"::error::{p}")
        print("Health check failed; leaving the published feed unchanged.")
        return 2

    resumes = load_resumes()
    if not resumes:
        print("::error::No resumes found in resumes/ — can't score jobs.")
        return 2

    import resume_matcher
    if cfg.get("semantic"):
        resume_matcher.USE_SEMANTIC = None  # auto: on iff the model is installed
        if resume_matcher._semantic_ready():
            # One batched encode for every candidate is ~10x faster than
            # embedding inside match_resumes one job at a time.
            resume_matcher.embed_many([resume_matcher.semantic_job_text(j) for j in jobs])
            print(f"Semantic matching on ({len(jobs)} jobs embedded).")
        else:
            print("::warning::semantic = true but sentence-transformers isn't installed; using keyword matching.")
    else:
        resume_matcher.USE_SEMANTIC = False

    def score_fn(job):
        m = match_resumes(job, resumes)
        if not m:
            return ("", 0.0, [])
        name, score, details = m[0]
        # Display only: the score stays snippet-based (calibrated that way), but
        # a 300-char snippet rarely names more than one skill, so the "matches
        # your resume on" line reads the full description instead.
        full = job.get("description_full")
        if not full:
            return (name, score, details.get("matched_skills", []))
        job_skills = _extract_skills(f"{job.get('title') or ''} {full}")
        return (name, score, sorted(job_skills & _resume_features(name, resumes[name])["skills"]))

    if args.sink == "sheet":
        seen, today_jobs = sheet_state_to_seen(sheet_rows, today)
    else:
        seen = load_seen(out)
        prune_seen(seen, today)
    picked, stats = select_jobs(jobs, seen, today_jobs, cfg, budget, score_fn)
    added_at = now.isoformat(timespec="minutes")
    batch = [to_record(p, cfg["resume_labels"], added_at) for p in picked]
    for r in batch:
        seen["ids"][r["id"]] = today
        seen["keys"][job_key(r)] = today
    # The sheet already holds earlier batches; only the page re-renders all of today.
    all_today = batch if args.sink == "sheet" else today_jobs + batch

    h1b_cache = load_h1b(state_dir)
    if cfg.get("h1b", True) and all_today:
        from h1b_lookup import _fetch_one, classify
        looked, failed = refresh_h1b(h1b_cache, [r["company"] for r in all_today], today, _fetch_one, classify)
        annotate_h1b(all_today, h1b_cache)
        print(f"H1B: looked up {looked} companies ({failed} failed; failures retry next run).")
        if looked and failed > looked / 2:
            print("::warning::Most H1B lookups failed — h1bdata.info may be down. Badges will fill in later.")

    print(f"Selection: {json.dumps(stats)}")
    total_today = len(today_jobs) + len(batch)

    if args.sink == "sheet":
        import sheet_sink
        added_label = now.strftime("%Y-%m-%d %H:%M")
        rows = [sheet_sink.to_sheet_row(r, added_label) for r in batch]
        if args.dry_run:
            print(f"[dry-run] Would append {len(rows)} rows ({_today_label(total_today, cfg['daily_cap'])}):")
            print(" | ".join(sheet_sink.COLUMNS))
            for row in rows:
                print(" | ".join(row))
        else:
            try:
                res = sheet_sink.append_rows(os.environ["SHEET_WEBHOOK_URL"], os.environ["SHEET_SECRET"], rows)
            except sheet_sink.SheetError as e:
                print(f"::error::{e}")
                return 2
            print(f"Appended {res.get('appended', 0)} rows to the sheet; "
                  f"{_today_label(total_today, cfg['daily_cap'])}, {res.get('total', '?')} rows total.")
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "h1b.json").write_text(json.dumps(h1b_cache, indent=0, sort_keys=True), encoding="utf-8")
    else:
        print(f"Published {len(batch)} new jobs this run; {_today_label(total_today, cfg['daily_cap'])}.")
        write_outputs(out, today=today, today_jobs=all_today, batch=batch, now=now, cfg=cfg,
                      seen=None if args.dry_run else seen, h1b=h1b_cache)

    if batch and not args.dry_run:
        from webhooks import configured_targets, notify_new_jobs
        if configured_targets():
            link = cfg.get("sheet_url") or cfg.get("feed_url") or None
            notify_new_jobs(batch, wait=True, link=link)
            print(f"Notified: {', '.join(configured_targets())}")
    return 0


def _load_dotenv(path: Path) -> None:
    """Stdlib .env reader (this module must import without third-party packages).

    Only run when invoked as a script, never from main(): tests call main()
    directly, and they must never pick up the real SHEET_* values from a local
    .env and write fake jobs into the real sheet. Existing environment wins, as
    with python-dotenv's default.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


if __name__ == "__main__":
    _load_dotenv(ROOT / ".env")
    sys.exit(main())
