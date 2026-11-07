import hashlib
import os
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path


import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).parent))

# Load .env early so ADZUNA/USAJOBS keys and webhook URLs are visible to the
# whole app (previously only fetcher/webhooks loaded it, so the sidebar's
# "Add Adzuna source" hint showed even when credentials were configured).
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from tracker import (
    bulk_update_status,
    STATUSES,
    delete_job,
    export_csv,
    get_all_jobs,
    get_company_stats,
    get_due_follow_ups,
    get_experience_breakdown,
    get_funnel_stats,
    get_jobs_by_status,
    get_location_breakdown,
    get_salary_stats,
    get_source_breakdown,
    get_weekly_trend,
    init_db,
    search_jobs,
    set_follow_up,
    set_notes,
    set_status,
    source_exists,
    upsert_jobs,
)
from resume_matcher import (
    SCORER_VERSION,
    best_resume,
    delete_resume,
    get_skill_gaps,
    load_resumes,
    match_resumes,
    save_resume,
    scorer_cache_key,
)
from vendor_utils import annotate_job_vendor, is_vendor_posting

st.set_page_config(
    page_title="Job Tracker",
    page_icon="💼",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Run schema setup once at import — every tracker call doing init_db() adds latency.
init_db()


# ── Cached helpers — prevent re-running expensive ops on every rerun ──────────
@st.cache_data(ttl=300, show_spinner=False)
def cached_load_resumes() -> dict[str, str]:
    """Cache resume PDF text extraction for 5 min."""
    return load_resumes()


@st.cache_data(ttl=30, show_spinner=False)
def cached_company_stats() -> dict[str, dict]:
    """Cache company velocity stats for 30 sec."""
    return get_company_stats()


@st.cache_data(ttl=15, show_spinner=False)
def cached_all_jobs() -> list[dict]:
    """All jobs from DB. Invalidated on save/apply via cached_all_jobs.clear()."""
    return get_all_jobs()


@st.cache_data(ttl=15, show_spinner=False)
def cached_jobs_by_status(status: str) -> list[dict]:
    return get_jobs_by_status(status)


@st.cache_data(ttl=15, show_spinner=False)
def cached_funnel_stats() -> dict:
    return get_funnel_stats()


@st.cache_data(ttl=30, show_spinner=False)
def cached_source_breakdown() -> dict[str, int]:
    return get_source_breakdown()


@st.cache_data(ttl=30, show_spinner=False)
def cached_location_breakdown() -> dict[str, int]:
    return get_location_breakdown()


@st.cache_data(ttl=30, show_spinner=False)
def cached_experience_breakdown() -> dict[str, int]:
    return get_experience_breakdown()


@st.cache_data(ttl=30, show_spinner=False)
def cached_salary_stats() -> dict:
    return get_salary_stats()


@st.cache_data(ttl=60, show_spinner=False)
def cached_search_jobs(query: str) -> list[dict]:
    return search_jobs(query)


@st.cache_data(ttl=60, show_spinner=False)
def cached_source_exists(source: str) -> bool:
    return source_exists(source)


def _invalidate_job_caches():
    """Call after any DB mutation (status change, notes, delete) so the next render shows fresh data."""
    cached_all_jobs.clear()
    cached_jobs_by_status.clear()
    cached_funnel_stats.clear()
    cached_search_jobs.clear()
    cached_source_exists.clear()
    cached_export_csv.clear()
    cached_pdf_report.clear()


# Score memo — one persistent dict via st.cache_resource, seeded from SQLite.
# Match scores for a (job, resume-set) pair never change, so they must survive
# DB mutations, reruns, AND restarts. IMPORTANT: a bare module-level dict does
# NOT work here — the main script re-executes top-to-bottom on every
# interaction, resetting any global. st.cache_resource returns the same object
# across reruns/sessions, and the SQLite seed makes cold starts fast too.
@st.cache_resource(show_spinner=False)
def _score_memo() -> dict:
    from tracker import load_score_cache, purge_score_cache
    try:
        # Drop rows written by an older scorer generation. Without this the DB
        # serves a mix of score scales — it held 853 rows across two generations
        # before SCORER_VERSION existed. @st.cache_resource means this runs once
        # per process, which is exactly the right frequency.
        purged = purge_score_cache(SCORER_VERSION + ":")
        if purged:
            print(f"[scores] purged {purged} stale cached scores (scorer {SCORER_VERSION})")
    except Exception:
        pass
    try:
        return load_score_cache()
    except Exception:
        return {}


def cached_match_for_job(job_id: str, job_title: str, job_desc: str,
                         job_company: str, resumes_key: str) -> tuple | None:
    """Match a single job against current resumes. Memoized by job_id+resumes_key."""
    memo = _score_memo()
    key = (job_id, resumes_key)
    hit = memo.get(key)
    if hit is not None:
        return hit
    resumes = cached_load_resumes()
    if not resumes:
        return None
    job = {"id": job_id, "title": job_title, "description_snippet": job_desc, "company": job_company}
    matches = match_resumes(job, resumes)
    if matches:
        memo[key] = matches[0]
        try:
            from tracker import save_scores
            save_scores({key: matches[0]})
        except Exception:
            pass
        return matches[0]
    return None


def cached_scores_for_jobs(rows: tuple, resumes_key: str, compute: bool = True) -> dict:
    """
    Bulk score jobs, memo-backed: only jobs not seen before are actually
    scored (then persisted in one batch). First render after a fetch pays the
    cost once; every interaction after that is dict lookups.

    compute=False returns ONLY what is already memoised (the memo is seeded from
    SQLite) and never invokes the scorer. The grouped Browse view uses that to
    put a match chip on company headers without paying a full scoring pass when
    the sort doesn't otherwise need one.
    """
    memo = _score_memo()
    out: dict[str, tuple] = {}
    new: dict[tuple, tuple] = {}
    resumes = None
    # Flush to SQLite every FLUSH_EVERY jobs instead of once at the very end.
    # On a slow host this loop can run for minutes; saving only at the end
    # means a crash/restart partway through (OOM, idle-sleep respawn) throws
    # away all of that CPU time with nothing persisted to show for it — the
    # in-process `memo` survives a same-process rerun, but not an actual
    # process restart. Flushing periodically bounds how much work a restart
    # can lose, and each retry after one converges instead of restarting from
    # zero forever.
    FLUSH_EVERY = 50

    def _flush():
        if not new:
            return
        try:
            from tracker import save_scores
            save_scores(new)
            new.clear()
        except Exception:
            pass

    for jid, title, desc, company in rows:
        key = (jid, resumes_key)
        hit = memo.get(key)
        if hit is None and not compute:
            continue
        if hit is None:
            if resumes is None:
                resumes = cached_load_resumes()
            if not resumes:
                break
            job = {"id": jid, "title": title, "description_snippet": desc, "company": company}
            matches = match_resumes(job, resumes)
            if matches:
                hit = matches[0]
                memo[key] = hit
                new[key] = hit
                if len(new) >= FLUSH_EVERY:
                    _flush()
        if hit:
            out[jid] = hit
    _flush()
    return out


@st.cache_data(ttl=60, show_spinner=False)
def cached_export_csv() -> str:
    return export_csv()


@st.cache_data(ttl=60, show_spinner=False)
def cached_pdf_report(applied_only: bool) -> bytes:
    from pdf_export import build_pdf
    stats = get_funnel_stats()
    jobs = get_all_jobs()
    if applied_only:
        jobs = [j for j in jobs if j.get("status") in ("applied", "interview", "offer", "rejected")]
    return build_pdf(stats, jobs, applied_only=applied_only)


@st.cache_data(ttl=60, show_spinner=False)
def cached_h1b_for_company(company: str) -> dict | None:
    """Cache H1B lookup for a company (cached-only — no HTTP from this fn)."""
    from h1b_lookup import get_cached_only
    return get_cached_only(company)


@st.cache_data(ttl=60, show_spinner=False)
def cached_h1b_company_set() -> set:
    """Set of companies with any H1B cache entry — one query instead of one per company."""
    from h1b_lookup import cached_company_names
    return cached_company_names()

STATUS_EMOJI = {
    "saved": "🔖",
    "applied": "📤",
    "interview": "🎯",
    "rejected": "❌",
    "offer": "🎉",
}

# ─── Color Scheme for Sources ───
SOURCE_COLORS = {
    "greenhouse": ("#16a34a", "#fff"),
    "lever": ("#7c3aed", "#fff"),
    "ashby": ("#0284c7", "#fff"),
    "remoteok": ("#06b6d4", "#fff"),
    "adzuna": ("#2563eb", "#fff"),
    "weworkremotely": ("#ea580c", "#fff"),
    "themuse": ("#db2777", "#fff"),
    "usajobs": ("#1d4ed8", "#fff"),
    "arbeitnow": ("#0f766e", "#fff"),
    "jobicy": ("#9333ea", "#fff"),
    "remotive": ("#ef4444", "#fff"),
    "himalayas": ("#0ea5e9", "#fff"),
    "workable": ("#22c55e", "#0f172a"),
    "smartrecruiters": ("#f97316", "#fff"),
    "linkedin": ("#0a66c2", "#fff"),
    "indeed": ("#003a9b", "#fff"),
    "glassdoor": ("#0caa41", "#fff"),
    "zip_recruiter": ("#7c3aed", "#fff"),
    "google": ("#ea4335", "#fff"),
    "amazon": ("#ff9900", "#0f172a"),
    "workday": ("#f38b00", "#fff"),
}

WORK_TYPE_COLORS = {
    "Remote": ("#16a34a", "#fff"),
    "Hybrid": ("#ca8a04", "#fff"),
    "Onsite": ("#64748b", "#fff"),
}

EXP_COLORS = {
    "Intern": ("#0891b2", "#fff"),
    "Junior": ("#2563eb", "#fff"),
    "Mid": ("#475569", "#fff"),
    "Senior": ("#7c3aed", "#fff"),
    "Manager": ("#ea580c", "#fff"),
}

STAGE_HEADER_COLORS = {
    "saved": "#64748b",
    "applied": "#2563eb",
    "interview": "#ea580c",
    "rejected": "#dc2626",
    "offer": "#16a34a",
}


@st.cache_data(show_spinner=False)
def _build_css(dark_mode: bool = True) -> str:
    """Build the (heavy, ~30KB) CSS string. Cached per theme so we only pay once."""
    if dark_mode:
        # Premium dark palette — slate base, indigo accents
        sidebar_bg = "linear-gradient(180deg, rgba(15,23,42,0.92) 0%, rgba(30,41,59,0.92) 100%)"
        sidebar_text = "#e2e8f0"
        button_bg = "linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%)"
        button_hover = "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)"
        card_border = "rgba(99, 102, 241, 0.15)"
        card_bg = "rgba(30, 41, 59, 0.45)"
        metric_bg = "rgba(30, 41, 59, 0.55)"
        metric_text = "#f1f5f9"
        pill_bg = "rgba(51, 65, 85, 0.5)"
        pill_text = "#cbd5e1"
        page_bg = "#0a0e1a"
        text_primary = "#f8fafc"
        text_secondary = "#94a3b8"
        glow = "rgba(99, 102, 241, 0.30)"
        accent = "#a78bfa"
        # Animated mesh gradient layers
        mesh1 = "radial-gradient(at 20% 20%, rgba(99, 102, 241, 0.15) 0px, transparent 50%)"
        mesh2 = "radial-gradient(at 80% 0%, rgba(139, 92, 246, 0.12) 0px, transparent 50%)"
        mesh3 = "radial-gradient(at 0% 100%, rgba(236, 72, 153, 0.08) 0px, transparent 50%)"
        mesh4 = "radial-gradient(at 90% 90%, rgba(59, 130, 246, 0.10) 0px, transparent 50%)"
    else:
        # Clean light palette — soft warm base
        sidebar_bg = "linear-gradient(180deg, rgba(255,255,255,0.85) 0%, rgba(248,250,252,0.85) 100%)"
        sidebar_text = "#1e293b"
        button_bg = "linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%)"
        button_hover = "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)"
        card_border = "rgba(99, 102, 241, 0.18)"
        card_bg = "rgba(255, 255, 255, 0.72)"
        metric_bg = "rgba(255, 255, 255, 0.85)"
        metric_text = "#0f172a"
        pill_bg = "rgba(241, 245, 249, 0.85)"
        pill_text = "#1e293b"
        page_bg = "#f8fafc"
        text_primary = "#0f172a"
        text_secondary = "#64748b"
        glow = "rgba(99, 102, 241, 0.18)"
        accent = "#7c3aed"
        mesh1 = "radial-gradient(at 20% 20%, rgba(167, 139, 250, 0.18) 0px, transparent 50%)"
        mesh2 = "radial-gradient(at 80% 0%, rgba(244, 114, 182, 0.12) 0px, transparent 50%)"
        mesh3 = "radial-gradient(at 0% 100%, rgba(96, 165, 250, 0.15) 0px, transparent 50%)"
        mesh4 = "radial-gradient(at 90% 90%, rgba(167, 139, 250, 0.10) 0px, transparent 50%)"

    return f"""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap');
    /* ── Hide default Streamlit chrome ── */
    #MainMenu {{visibility: hidden;}}
    footer {{visibility: hidden;}}
    header {{visibility: hidden;}}

    /* ── Global typography ── */
    html, body, [class*="css"] {{
        font-family: 'Inter', 'Segoe UI', system-ui, sans-serif;
        letter-spacing: -0.005em;
    }}

    /* ── Static mesh-gradient background — no animation, no continuous repaints ── */
    [data-testid="stAppViewContainer"] {{
        background: {page_bg};
        background-image: {mesh1}, {mesh2}, {mesh3}, {mesh4};
        background-attachment: fixed;
    }}

    /* Tighten main container padding */
    .block-container {{
        padding-top: 1.5rem !important;
        padding-bottom: 3rem !important;
        max-width: 1240px !important;
    }}

    /* Card fade-in removed — Streamlit re-renders cards on every interaction,
       so the animation was flickering after every button press / filter change. */

    /* ── Sidebar ── */
    [data-testid="stSidebar"] {{
        background: {sidebar_bg} !important;
        color: {sidebar_text} !important;
        border-right: 1px solid {card_border} !important;
    }}
    [data-testid="stSidebar"] .stButton > button {{
        background: {button_bg} !important;
        color: #fff !important;
        border: none !important;
        border-radius: 10px !important;
        font-weight: 600 !important;
        letter-spacing: 0.01em !important;
        box-shadow: 0 2px 10px {glow} !important;
        transition: background 0.15s ease, box-shadow 0.15s ease !important;
    }}
    [data-testid="stSidebar"] .stButton > button:hover {{
        background: {button_hover} !important;
        box-shadow: 0 4px 14px {glow} !important;
    }}
    [data-testid="stSidebar"] label, [data-testid="stSidebar"] .stMarkdown p {{
        color: {sidebar_text} !important;
    }}

    /* Sidebar nav radio — pill-style options */
    [data-testid="stSidebar"] [role="radiogroup"] {{
        gap: 4px !important;
    }}
    [data-testid="stSidebar"] [role="radiogroup"] label {{
        background: transparent !important;
        border-radius: 10px !important;
        padding: 9px 14px !important;
        transition: background 0.15s ease !important;
        cursor: pointer;
    }}
    [data-testid="stSidebar"] [role="radiogroup"] label:hover {{
        background: rgba(99, 102, 241, 0.10) !important;
    }}
    [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) {{
        background: linear-gradient(135deg, rgba(99, 102, 241, 0.18), rgba(139, 92, 246, 0.10)) !important;
        box-shadow: inset 3px 0 0 {accent} !important;
    }}

    /* ── Theme toggle — circular icon button ── */
    .theme-toggle-wrapper {{
        display: flex;
        justify-content: flex-end;
    }}
    .theme-toggle-wrapper .stButton > button {{
        width: 38px !important;
        height: 38px !important;
        padding: 0 !important;
        border-radius: 50% !important;
        background: {pill_bg} !important;
        color: {accent} !important;
        font-size: 1.1rem !important;
        box-shadow: none !important;
        border: 1px solid {card_border} !important;
        transition: background 0.2s ease, box-shadow 0.2s ease !important;
    }}
    .theme-toggle-wrapper .stButton > button:hover {{
        background: linear-gradient(135deg, rgba(99,102,241,0.2), rgba(139,92,246,0.2)) !important;
        box-shadow: 0 0 14px {glow} !important;
    }}

    /* ── Job card containers — solid bg (backdrop-filter is a known perf killer) ── */
    [data-testid="stVerticalBlockBorderWrapper"] {{
        border-radius: 16px !important;
        border: 1px solid {card_border} !important;
        background: {card_bg} !important;
        transition: box-shadow 0.2s ease, border-color 0.2s ease !important;
        margin-bottom: 12px !important;
        padding: 16px 20px !important;
    }}
    [data-testid="stVerticalBlockBorderWrapper"]:hover {{
        box-shadow: 0 4px 16px {glow} !important;
        border-color: {accent}55 !important;
    }}

    /* ── Metric cards ── */
    [data-testid="metric-container"] {{
        background: {metric_bg} !important;
        border: 1px solid {card_border} !important;
        border-radius: 14px !important;
        padding: 14px 16px !important;
        transition: box-shadow 0.2s ease !important;
    }}
    [data-testid="metric-container"]:hover {{
        box-shadow: 0 4px 14px {glow};
    }}
    [data-testid="metric-container"] [data-testid="stMetricValue"] {{
        font-size: 1.8rem !important;
        font-weight: 800 !important;
        background: linear-gradient(135deg, {text_primary}, {accent}) !important;
        -webkit-background-clip: text !important;
        -webkit-text-fill-color: transparent !important;
        background-clip: text !important;
        line-height: 1.1 !important;
    }}
    [data-testid="metric-container"] [data-testid="stMetricLabel"] {{
        font-size: 0.7rem !important;
        font-weight: 700 !important;
        text-transform: uppercase !important;
        letter-spacing: 0.08em !important;
        opacity: 0.7 !important;
        color: {text_secondary} !important;
    }}

    /* Action buttons — refined with smooth interaction */
    .stButton > button, .stDownloadButton > button {{
        border-radius: 9px !important;
        font-weight: 600 !important;
        font-size: 0.82rem !important;
        padding: 5px 12px !important;
        border: 1px solid {card_border} !important;
        background: {card_bg} !important;
        color: {text_primary} !important;
        transition: border-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease !important;
    }}
    .stButton > button:hover, .stDownloadButton > button:hover {{
        border-color: {accent} !important;
        box-shadow: 0 2px 8px {glow} !important;
        color: {accent} !important;
    }}
    .stButton > button:active, .stDownloadButton > button:active {{
        transition: none !important;
    }}

    /* Apply link-button — primary action accent */
    .stLinkButton > a {{
        border-radius: 9px !important;
        font-weight: 700 !important;
        font-size: 0.82rem !important;
        padding: 5px 12px !important;
        background: {button_bg} !important;
        color: #fff !important;
        border: none !important;
        text-decoration: none !important;
        box-shadow: 0 2px 8px {glow} !important;
        transition: box-shadow 0.15s ease !important;
    }}
    .stLinkButton > a:hover {{
        box-shadow: 0 4px 14px {glow} !important;
        color: #fff !important;
    }}

    /* Search input — premium feel */
    .stTextInput > div > div > input {{
        border-radius: 12px !important;
        border: 1px solid {card_border} !important;
        background: {card_bg} !important;
        padding: 12px 16px !important;
        font-size: 0.95rem !important;
        color: {text_primary} !important;
        transition: border-color 0.2s ease, box-shadow 0.2s ease !important;
    }}
    .stTextInput > div > div > input:focus {{
        border-color: {accent} !important;
        box-shadow: 0 0 0 4px {glow}, 0 4px 16px {glow} !important;
        outline: none !important;
    }}

    /* Multiselect / select smoothing */
    [data-baseweb="select"] > div {{
        border-radius: 10px !important;
        border-color: {card_border} !important;
        background: {card_bg} !important;
        transition: border-color 0.2s ease !important;
    }}
    [data-baseweb="select"] > div:hover {{
        border-color: {accent} !important;
    }}

    /* Slider — themed track */
    .stSlider [data-baseweb="slider"] [role="slider"] {{
        background: {accent} !important;
        box-shadow: 0 2px 10px {glow} !important;
        transition: transform 0.2s ease !important;
    }}
    .stSlider [data-baseweb="slider"] [role="slider"]:hover {{
        transform: scale(1.2);
    }}

    /* Spinner — accent color */
    .stSpinner > div > div {{
        border-top-color: {accent} !important;
    }}

    /* Scrollbar styling */
    ::-webkit-scrollbar {{ width: 10px; height: 10px; }}
    ::-webkit-scrollbar-track {{ background: transparent; }}
    ::-webkit-scrollbar-thumb {{
        background: {card_border};
        border-radius: 999px;
    }}
    ::-webkit-scrollbar-thumb:hover {{ background: {accent}; }}

    /* H1B prefetch banner */
    .h1b-prefetch-banner {{
        padding: 10px 14px;
        background: linear-gradient(135deg, rgba(20, 184, 166, 0.10), rgba(99, 102, 241, 0.08));
        border: 1px solid rgba(20, 184, 166, 0.20);
        border-radius: 10px;
        font-size: 0.85rem;
        color: {text_secondary};
        display: flex;
        align-items: center;
        height: 100%;
    }}

    /* ── Badge styling ── */
    .badge {{
        display: inline-block;
        padding: 2px 10px;
        border-radius: 6px;
        font-size: 0.68rem;
        font-weight: 700;
        letter-spacing: 0.03em;
        line-height: 1.5;
        margin-right: 5px;
        margin-bottom: 3px;
        vertical-align: middle;
    }}

    .stat-pill {{
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 5px 12px;
        border-radius: 999px;
        font-size: 0.78rem;
        font-weight: 600;
        margin: 3px;
        background: {pill_bg};
        color: {pill_text};
        border: 1px solid {card_border};
    }}

    /* ── Page header — static gradient (animated shimmer was forcing repaints) ── */
    .gradient-header {{
        background: linear-gradient(120deg, #6366f1 0%, #8b5cf6 50%, #ec4899 100%);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        background-clip: text;
        font-weight: 800;
        font-size: 2.2rem;
        margin: 0 0 6px 0;
        letter-spacing: -0.025em;
    }}
    .page-subtitle {{
        color: {text_secondary};
        font-size: 0.92rem;
        margin: 0 0 22px 0;
    }}

    /* ── Skill gap pill ── */
    .skill-gap {{
        display: inline-block;
        padding: 2px 9px;
        border-radius: 6px;
        font-size: 0.68rem;
        font-weight: 600;
        margin: 2px;
        background: rgba(239, 68, 68, 0.10);
        color: #ef4444;
        border: 1px solid rgba(239, 68, 68, 0.25);
    }}
    .skill-match {{
        display: inline-block;
        padding: 2px 9px;
        border-radius: 6px;
        font-size: 0.68rem;
        font-weight: 600;
        margin: 2px;
        background: rgba(34, 197, 94, 0.10);
        color: #22c55e;
        border: 1px solid rgba(34, 197, 94, 0.25);
    }}

    /* ── Score bar ── */
    .score-bar-bg {{
        height: 5px;
        border-radius: 999px;
        background: rgba(148, 163, 184, 0.18);
        overflow: hidden;
        margin-top: 3px;
    }}
    .score-bar-fill {{
        height: 100%;
        border-radius: 999px;
        transition: width 0.6s ease;
    }}

    /* H1B sponsorship panel — inline year-by-year history per job card */
    .h1b-panel {{
        margin-top: 8px;
        padding: 8px 12px;
        background: rgba(20, 184, 166, 0.06);
        border: 1px solid rgba(20, 184, 166, 0.20);
        border-radius: 10px;
    }}
    .h1b-panel--none, .h1b-panel--unknown {{
        background: rgba(148, 163, 184, 0.06);
        border-color: rgba(148, 163, 184, 0.18);
    }}
    .h1b-header {{
        display: flex;
        align-items: baseline;
        gap: 10px;
        margin-bottom: 6px;
    }}
    .h1b-label {{
        font-size: 0.75rem;
        font-weight: 700;
        color: #0d9488;
        letter-spacing: 0.02em;
    }}
    .h1b-summary {{
        font-size: 0.72rem;
        color: {text_secondary};
        font-weight: 500;
    }}
    .h1b-empty {{
        font-size: 0.72rem;
        color: {text_secondary};
        font-style: italic;
        margin-left: 8px;
    }}
    .h1b-years {{
        display: flex;
        gap: 8px;
        flex-wrap: wrap;
    }}
    .h1b-year-pill {{
        display: flex;
        flex-direction: column;
        align-items: center;
        min-width: 56px;
        padding: 4px 8px;
        background: rgba(255, 255, 255, 0.04);
        border-radius: 8px;
    }}
    .h1b-year {{
        font-size: 0.66rem;
        font-weight: 600;
        color: {text_secondary};
        letter-spacing: 0.04em;
    }}
    .h1b-count {{
        font-size: 0.95rem;
        font-weight: 800;
        color: {text_primary};
        line-height: 1.1;
        margin-top: 1px;
    }}
    .h1b-bar {{
        width: 100%;
        height: 3px;
        background: rgba(148, 163, 184, 0.18);
        border-radius: 999px;
        margin-top: 4px;
        overflow: hidden;
    }}
    .h1b-bar-fill {{
        height: 100%;
        border-radius: 999px;
        transition: width 0.5s ease;
    }}

    /* Company velocity chip */
    .company-chip {{
        display: inline-flex;
        align-items: baseline;
        gap: 6px;
        padding: 3px 9px;
        border-radius: 999px;
        font-size: 0.72rem;
        font-weight: 700;
        line-height: 1.3;
        white-space: nowrap;
    }}
    .company-chip-detail {{
        font-weight: 500;
        font-size: 0.68rem;
        opacity: 0.85;
        margin-left: 2px;
    }}

    /* Score chip — visible at-a-glance match indicator */
    .score-chip {{
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 3px 10px;
        border-radius: 999px;
        font-size: 0.75rem;
        font-weight: 700;
        line-height: 1.3;
    }}
    .score-chip.high {{
        background: rgba(34, 197, 94, 0.14);
        color: #16a34a;
        border: 1px solid rgba(34, 197, 94, 0.3);
    }}
    .score-chip.med {{
        background: rgba(234, 179, 8, 0.14);
        color: #ca8a04;
        border: 1px solid rgba(234, 179, 8, 0.3);
    }}
    .score-chip.low {{
        background: rgba(239, 68, 68, 0.12);
        color: #ef4444;
        border: 1px solid rgba(239, 68, 68, 0.25);
    }}

    /* Job title */
    .job-title {{
        font-size: 1.02rem;
        font-weight: 700;
        color: {text_primary};
        line-height: 1.3;
    }}
    .job-company {{
        font-size: 0.85rem;
        color: {text_secondary};
        font-weight: 500;
    }}
    .job-meta {{
        font-size: 0.78rem;
        color: {text_secondary};
        margin-top: 4px;
    }}

    /* Section divider */
    hr {{
        border: 0 !important;
        border-top: 1px solid {card_border} !important;
        margin: 1rem 0 !important;
    }}

    /* Expander */
    .streamlit-expanderHeader {{
        font-size: 0.85rem !important;
        font-weight: 600 !important;
        background: transparent !important;
        border-radius: 8px !important;
    }}

    /* Toast messages */
    [data-testid="stToast"] {{
        border-radius: 12px !important;
        font-weight: 500 !important;
    }}

    /* ── Apply — real anchor styled as primary button ── */
    .apply-link-real {{
        display: flex;
        align-items: center;
        justify-content: center;
        border-radius: 9px;
        background: linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%);
        color: #fff !important;
        text-decoration: none !important;
        font-weight: 700;
        font-size: 0.82rem;
        padding: 5px 12px;
        width: 100%;
        box-sizing: border-box;
        box-shadow: 0 2px 12px {glow};
        transition: all 0.2s cubic-bezier(0.34, 1.56, 0.64, 1);
        cursor: pointer;
        user-select: none;
    }}
    .apply-link-real:hover {{
        transform: translateY(-2px) scale(1.05);
        box-shadow: 0 8px 24px {glow};
        color: #fff !important;
        text-decoration: none !important;
    }}
    .apply-link-real:active {{ transform: scale(0.92); }}

    /* ── Primary Apply button — gradient ── */
    [data-testid="stBaseButton-primary"] {{
        background: linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%) !important;
        color: #fff !important;
        border: none !important;
        box-shadow: 0 2px 12px {glow} !important;
        transition: box-shadow 0.15s ease !important;
    }}
    [data-testid="stBaseButton-primary"]:hover {{
        box-shadow: 0 4px 16px {glow} !important;
    }}

    /* ── Applied tab — fly-in animation ── */
    @keyframes flyInRight {{
        from {{ opacity: 0; transform: translateX(50px) scale(0.95); }}
        to   {{ opacity: 1; transform: translateX(0)   scale(1);    }}
    }}
    .just-applied-banner {{
        display: flex;
        align-items: center;
        gap: 14px;
        padding: 14px 18px;
        background: linear-gradient(135deg, rgba(99,102,241,0.13), rgba(139,92,246,0.09));
        border: 1px solid rgba(99,102,241,0.32);
        border-radius: 14px;
        margin-bottom: 14px;
        animation: flyInRight 0.45s cubic-bezier(0.34, 1.56, 0.64, 1) both;
    }}
    .just-applied-icon {{ font-size: 1.5rem; }}
    .just-applied-label {{
        font-size: 0.7rem;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.07em;
        color: {accent};
        margin-bottom: 2px;
    }}
    .just-applied-name {{
        font-size: 0.95rem;
        font-weight: 600;
        color: {text_primary};
    }}
    .badge-new {{
        display: inline-block;
        padding: 1px 7px;
        border-radius: 5px;
        font-size: 0.6rem;
        font-weight: 800;
        letter-spacing: 0.08em;
        text-transform: uppercase;
        background: linear-gradient(135deg, #6366f1, #8b5cf6);
        color: #fff;
        vertical-align: middle;
        margin-left: 6px;
        animation: flyInRight 0.3s ease-out both;
    }}

    /* ── Pagination controls ── */
    .page-info {{
        text-align: center;
        font-size: 0.78rem;
        color: {text_secondary};
        padding: 6px 0;
    }}
    </style>
    """


def _inject_css(dark_mode: bool = True):
    """Inject custom CSS once per page render — the heavy string is cached."""
    st.markdown(_build_css(dark_mode), unsafe_allow_html=True)


def _badge(text: str, bg: str, fg: str = "#fff") -> str:
    """Create an HTML badge with color."""
    return f'<span class="badge" style="background:{bg};color:{fg};">{text}</span>'


def _source_badge(source: str) -> str:
    bg, fg = SOURCE_COLORS.get(source, ("#94a3b8", "#fff"))
    label = source.replace("_", " ").replace("weworkremotely", "WWR").title()
    return _badge(label, bg, fg)


def _work_badge(work_type: str) -> str:
    bg, fg = WORK_TYPE_COLORS.get(work_type, ("#94a3b8", "#fff"))
    return _badge(work_type, bg, fg)


def _exp_badge(exp: str) -> str:
    bg, fg = EXP_COLORS.get(exp, ("#94a3b8", "#fff"))
    return _badge(exp, bg, fg)


def _vendor_badge(vendor_name: str = "") -> str:
    label = f"Vendor: {vendor_name}" if vendor_name else "Vendor"
    return _badge(label, "#f59e0b", "#111827")


def _stage_header(label: str, count: int, stage_key: str) -> None:
    color = STAGE_HEADER_COLORS.get(stage_key, "#334155")
    st.markdown(
        f'<h4 style="color:{color};margin-bottom:8px;margin-top:0px;">{label} ({count})</h4>',
        unsafe_allow_html=True,
    )


def _rel_time(dt_str: str) -> str:
    if not dt_str:
        return ""
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except Exception:
        return dt_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    if delta.total_seconds() < 0:
        return "just now"  # clock skew / future-dated posting
    days = delta.days
    hours = delta.seconds // 3600
    if days == 0:
        return f"{hours}h ago" if hours > 0 else "just now"
    if days == 1:
        return "1 day ago"
    return f"{days}d ago"


def _ensure_vendor_columns(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df

    df = df.copy()

    # Rows are annotated at fetch time, so is_vendor is 0/1 for everything the
    # pipeline inserted. Only rows where the column is genuinely missing/NULL
    # (pre-migration DBs) need re-detection — running annotate_job_vendor over
    # every is_vendor==0 row (i.e. ALL normal jobs) on every render was a major
    # slowdown: ~100 vendor-alias regexes × every row × every interaction.
    if "is_vendor" in df.columns:
        needs_detection = pd.to_numeric(df["is_vendor"], errors="coerce").isna()
    else:
        needs_detection = pd.Series(True, index=df.index)

    defaults = {
        "is_vendor": 0,
        "vendor_name": "",
        "client_hint": "",
    }
    for col, default in defaults.items():
        if col not in df.columns:
            df[col] = default
        else:
            df[col] = df[col].fillna(default)

    df["is_vendor"] = pd.to_numeric(df["is_vendor"], errors="coerce").fillna(0).astype(int)
    if needs_detection.any():
        for idx in df[needs_detection].index:
            info = annotate_job_vendor(df.loc[idx].to_dict())
            if int(info.get("is_vendor") or 0) == 1:
                df.at[idx, "is_vendor"] = 1
                df.at[idx, "vendor_name"] = info.get("vendor_name", "")
                df.at[idx, "client_hint"] = info.get("client_hint", "")

    return df


def sidebar_nav():
    # Title + circular theme toggle (top of sidebar)
    col_title, col_theme = st.sidebar.columns([5, 1])
    with col_title:
        st.markdown(
            '<div style="font-size:1.4rem;font-weight:800;letter-spacing:-0.02em;'
            'background:linear-gradient(135deg, #6366f1, #ec4899);'
            '-webkit-background-clip:text;-webkit-text-fill-color:transparent;'
            'padding:6px 0 2px 0;">💼 Job Tracker</div>',
            unsafe_allow_html=True,
        )
    with col_theme:
        st.markdown('<div class="theme-toggle-wrapper">', unsafe_allow_html=True)
        theme_icon = "☾" if st.session_state.dark_mode else "☀"
        if st.button(theme_icon, help="Toggle dark/light mode", key="theme_toggle"):
            st.session_state.dark_mode = not st.session_state.dark_mode
            st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

    page = st.sidebar.radio(
        "Navigate",
        ["🔍 Browse Jobs", "Vendors", "📋 Tracker", "📊 Analytics", "⏰ Follow-Ups", "📄 Resumes",
         "📥 Feed Import"],
        label_visibility="collapsed",
    )
    # Adzuna setup hint
    import os
    if not os.environ.get("ADZUNA_APP_ID"):
        with st.sidebar.expander("➕ Add Adzuna source", expanded=False):
            st.caption(
                "Adzuna gives access to thousands more US jobs (free API).\n\n"
                "1. Register at [developer.adzuna.com](https://developer.adzuna.com/)\n"
                "2. Copy `.env.example` → `.env`\n"
                "3. Fill in your `ADZUNA_APP_ID` and `ADZUNA_APP_KEY`\n"
                "4. Restart the dashboard"
            )

    st.sidebar.divider()
    if st.sidebar.button("♻️ Rescore all", width="stretch",
                         help="Clear cached resume-match scores and recompute from scratch"):
        from tracker import purge_score_cache
        n = purge_score_cache()
        _score_memo.clear()
        st.sidebar.success(f"Cleared {n} cached scores.")
        st.rerun()
    # Render's free tier logs "Setting WEB_CONCURRENCY=1 based on available CPUs"
    # at boot — a single shared vCPU and 512MB RAM. The default fetch concurrency
    # (16, sized for a real machine) was observed crashing that box mid-fetch:
    # the service log showed repeated unscheduled restarts a few minutes apart
    # whenever Fetch New Jobs was clicked, which wipes the (ephemeral) DB before
    # upsert_jobs ever runs — looks like "nothing happens" from the UI.
    #
    # This is NOT Render-specific — it's "free-tier shared-CPU host", which is
    # just as true on Streamlit Community Cloud or anywhere else this gets
    # deployed. Rather than guess at each platform's own env vars, set
    # LOW_RESOURCE_MODE=1 as a secret/env var on whichever host needs it. RENDER
    # is additionally auto-detected as a convenience since Render sets it itself.
    _low_resource = bool(os.environ.get("LOW_RESOURCE_MODE")) or bool(os.environ.get("RENDER"))
    _fetch_workers = 4 if _low_resource else None
    # Scoring is a SEPARATE cost from fetching — it's a plain CPU-bound loop
    # (match_resumes × every resume) over every row the fetch keeps, and it
    # ALSO runs on this box's single throttled vCPU. Measured 51s locally,
    # single-threaded, for 719 jobs × 5 resumes — Render stretched that past 5
    # minutes on top of the fetch itself. max_results/per_company_cap don't
    # affect fetch time (see aggregate()'s docstring) but DO cap how many rows
    # end up in the DB, which is what scoring, H1B lookups, and rendering all
    # iterate over afterward — so shrinking them here is what actually buys
    # back time on every render after the fetch, not just this one.
    _fetch_max_results = 250 if _low_resource else 1000
    _fetch_company_cap = 15 if _low_resource else 40
    _fetch_spinner_msg = (
        "Fetching jobs — this host has limited CPU/memory, can take 5-10 minutes. "
        "Don't close this tab or click again."
        if _low_resource else
        "Fetching jobs from all sources — usually 30-60 seconds..."
    )
    if st.sidebar.button("🔄 Fetch New Jobs", width="stretch", help="Pull latest postings from all sources"):
        with st.spinner(_fetch_spinner_msg):
            try:
                from aggregator import aggregate
                jobs, meta = aggregate(max_results=_fetch_max_results, days=14,
                                       per_company_cap=_fetch_company_cap,
                                       max_workers=_fetch_workers)
                upsert_jobs(jobs)
                _invalidate_job_caches()
                cached_company_stats.clear()
                cached_source_breakdown.clear()
                cached_location_breakdown.clear()
                cached_experience_breakdown.clear()
                st.session_state["last_fetch_time"] = datetime.now(timezone.utc)
                st.session_state["last_fetch_counts"] = meta.get("final_counts", {})
                st.sidebar.success(f"Saved {meta['final']} jobs!")
                st.rerun()
            except Exception as e:
                st.sidebar.error(f"Error: {e}")

    # "Last fetched" timestamp display
    last_fetch = st.session_state.get("last_fetch_time")
    if last_fetch:
        delta_min = int((datetime.now(timezone.utc) - last_fetch).total_seconds() / 60)
        st.sidebar.caption(f"Last fetched: {delta_min} min ago")
        last_counts = st.session_state.get("last_fetch_counts", {})
        if last_counts:
            breakdown = "  ·  ".join(
                f"{s}: {c}" for s, c in sorted(last_counts.items()) if c > 0
            )
            st.sidebar.caption(breakdown)

    # Webhook status — show configured targets so user knows alerts will fire
    try:
        from webhooks import configured_targets
        targets = configured_targets()
        if targets:
            st.sidebar.caption(f"🔔 Alerts: {', '.join(targets)}")
    except Exception:
        pass

    return page


def _score_bar(score: float) -> str:
    pct = int(score * 100)
    if pct >= 70:
        color = "#22c55e"
    elif pct >= 40:
        color = "#eab308"
    else:
        color = "#ef4444"
    return (
        f'<div style="display:flex;align-items:center;gap:8px;">'
        f'<span style="font-weight:700;font-size:0.85rem;color:{color};">{pct}%</span>'
        f'<div class="score-bar-bg" style="flex:1;max-width:120px;">'
        f'<div class="score-bar-fill" style="width:{pct}%;background:{color};"></div>'
        f'</div></div>'
    )


def _score_chip(score: float) -> str:
    pct = int(score * 100)
    if pct >= 70:
        cls, icon = "high", "✓"
    elif pct >= 40:
        cls, icon = "med", "•"
    else:
        cls, icon = "low", "!"
    return f'<span class="score-chip {cls}">{icon} {pct}% match</span>'


_VELOCITY_LABELS = {
    "hot":    ("🔥 Hot",    "rgba(239, 68, 68, 0.14)",  "#dc2626", "rgba(239, 68, 68, 0.35)"),
    "active": ("📈 Active", "rgba(34, 197, 94, 0.12)",  "#16a34a", "rgba(34, 197, 94, 0.30)"),
    "steady": ("🏢 Steady", "rgba(59, 130, 246, 0.10)", "#2563eb", "rgba(59, 130, 246, 0.25)"),
    "quiet":  ("💤 Quiet",  "rgba(148, 163, 184, 0.15)","#64748b", "rgba(148, 163, 184, 0.30)"),
    "single": ("⚠ Single",  "rgba(234, 179, 8, 0.14)",  "#ca8a04", "rgba(234, 179, 8, 0.30)"),
    "ghost":  ("👻 Ghost?", "rgba(239, 68, 68, 0.10)",  "#b91c1c", "rgba(239, 68, 68, 0.30)"),
}

_H1B_LABELS = {
    "heavy":      ("🛂 Heavy",      "rgba(20, 184, 166, 0.16)",  "#0d9488", "rgba(20, 184, 166, 0.35)"),
    "active":     ("🛂 Active",     "rgba(20, 184, 166, 0.12)",  "#14b8a6", "rgba(20, 184, 166, 0.30)"),
    "moderate":   ("🛂 Moderate",   "rgba(59, 130, 246, 0.10)",  "#2563eb", "rgba(59, 130, 246, 0.25)"),
    "historical": ("🛂 Historical", "rgba(168, 85, 247, 0.10)",  "#7c3aed", "rgba(168, 85, 247, 0.25)"),
    "rare":       ("🛂 Rare",       "rgba(234, 179, 8, 0.12)",   "#ca8a04", "rgba(234, 179, 8, 0.30)"),
    "none":       ("✗ No H1B",     "rgba(148, 163, 184, 0.12)", "#64748b", "rgba(148, 163, 184, 0.25)"),
    "unknown":    ("? H1B",         "rgba(148, 163, 184, 0.10)", "#94a3b8", "rgba(148, 163, 184, 0.20)"),
}


def _h1b_chip(stats: dict | None, classification: str = None) -> str:
    """Render H1B sponsorship chip for a company."""
    from h1b_lookup import classify as _classify
    if classification is None:
        classification = _classify(stats) if stats else "unknown"

    label, bg, fg, border = _H1B_LABELS.get(classification, _H1B_LABELS["unknown"])
    if not stats or classification in ("unknown", "none"):
        detail = "no H1B filings found" if classification == "none" else "no data yet"
        return (
            f'<span class="company-chip" '
            f'style="background:{bg};color:{fg};border:1px solid {border};" '
            f'title="{detail}">{label}</span>'
        )

    total = stats.get("total", 0)
    latest_year = stats.get("latest_year")
    by_year = stats.get("by_year", {})
    recent = by_year.get(latest_year, 0) if latest_year else 0
    avg_salary = stats.get("avg_salary", 0)

    detail_parts = []
    if recent > 0 and latest_year:
        detail_parts.append(f"{recent} in FY{str(latest_year)[-2:]}")
    if total > recent and total > 0:
        detail_parts.append(f"{total} total")
    if avg_salary:
        detail_parts.append(f"avg ${avg_salary // 1000}k")
    detail = " · ".join(detail_parts) or f"{total} filings"

    return (
        f'<span class="company-chip" '
        f'style="background:{bg};color:{fg};border:1px solid {border};" '
        f'title="{detail}">{label}'
        f'<span class="company-chip-detail">{detail}</span></span>'
    )


def _h1b_panel(stats: dict | None) -> str:
    """
    Inline panel showing year-by-year H1B sponsorship history.
    Renders below the meta row of each job card.
    """
    from h1b_lookup import classify as _classify

    if not stats:
        return (
            '<div class="h1b-panel h1b-panel--unknown">'
            '<span class="h1b-label">🛂 H1B</span>'
            '<span class="h1b-empty">no data</span></div>'
        )

    total = stats.get("total", 0)
    by_year = stats.get("by_year", {})
    avg_salary = stats.get("avg_salary", 0)
    classification = _classify(stats)

    if total == 0:
        return (
            '<div class="h1b-panel h1b-panel--none">'
            '<span class="h1b-label">🛂 H1B</span>'
            '<span class="h1b-empty">No sponsorship history on file</span></div>'
        )

    # Pick a header color matching the classification
    _, _, fg, _ = _H1B_LABELS.get(classification, _H1B_LABELS["moderate"])

    # Render up to last 5 years (newest first)
    years_sorted = sorted(by_year.keys(), reverse=True)[:5]
    max_count = max(by_year[y] for y in years_sorted) if years_sorted else 1

    year_pills = ""
    for y in years_sorted:
        cnt = by_year[y]
        # Bar width as % of max for that company
        bar_pct = int((cnt / max_count) * 100) if max_count else 0
        year_pills += (
            f'<div class="h1b-year-pill">'
            f'<span class="h1b-year">{y}</span>'
            f'<span class="h1b-count">{cnt}</span>'
            f'<div class="h1b-bar"><div class="h1b-bar-fill" '
            f'style="width:{bar_pct}%;background:{fg};"></div></div>'
            f'</div>'
        )

    avg_str = f" · avg ${avg_salary // 1000}k" if avg_salary else ""
    summary = (
        f'<span class="h1b-label" style="color:{fg};">🛂 H1B Sponsorship</span>'
        f'<span class="h1b-summary">{total} filing{"s" if total != 1 else ""}{avg_str}</span>'
    )

    return (
        f'<div class="h1b-panel">'
        f'<div class="h1b-header">{summary}</div>'
        f'<div class="h1b-years">{year_pills}</div>'
        f'</div>'
    )


def _company_chip(stats: dict) -> str:
    """One-line company hiring signal — velocity + open-roles count."""
    if not stats:
        return ""
    velocity = stats.get("velocity", "steady")
    label, bg, fg, border = _VELOCITY_LABELS.get(velocity, _VELOCITY_LABELS["steady"])
    total = stats.get("total", 0)
    fresh = stats.get("fresh_7d", 0)
    days_tracked = stats.get("days_tracked", 0)

    # Tooltip-ish detail line
    detail_parts = [f"{total} role{'s' if total != 1 else ''}"]
    if fresh > 0:
        detail_parts.append(f"+{fresh} new this week")
    if days_tracked > 0:
        if days_tracked < 7:
            detail_parts.append(f"tracked {days_tracked}d")
        elif days_tracked < 30:
            detail_parts.append(f"tracked {days_tracked // 7}w")
        else:
            detail_parts.append(f"tracked {days_tracked // 30}mo")

    detail = " · ".join(detail_parts)
    return (
        f'<span class="company-chip" '
        f'style="background:{bg};color:{fg};border:1px solid {border};" '
        f'title="{detail}">{label}'
        f'<span class="company-chip-detail">{detail}</span></span>'
    )


def _render_job_cards(
    filtered: "pd.DataFrame",
    job_scores: dict,
    company_stats: dict,
    h1b_stats: dict,
    key_prefix: str = "",
    is_applied: bool = False,
    highlight_id: str = "",
):
    if filtered.empty:
        if is_applied:
            st.markdown("""
            <div style="text-align:center;padding:50px 20px;opacity:0.6;">
              <div style="font-size:2.5rem;">📤</div>
              <h4 style="margin:8px 0;">No applied jobs yet</h4>
              <p>Click <b>Apply</b> on any job to track it here.</p>
            </div>
            """, unsafe_allow_html=True)
        else:
            st.markdown("""
            <div style="text-align:center;padding:50px 20px;opacity:0.6;">
              <div style="font-size:2.5rem;">🔍</div>
              <h4 style="margin:8px 0;">No matches</h4>
              <p>Try widening your filters or lowering the min match score.</p>
            </div>
            """, unsafe_allow_html=True)
        return

    for _, job in filtered.iterrows():
        source = job["source"]
        work_type = job.get("work_type", "Onsite")
        exp = job.get("experience_level", "Mid")
        age = _rel_time(job["posted_at"])
        is_vendor = int(job.get("is_vendor") or 0) == 1
        vendor_name = str(job.get("vendor_name") or "")
        client_hint = str(job.get("client_hint") or "")

        posted_dt = None
        try:
            posted_dt = datetime.fromisoformat(str(job["posted_at"]).replace("Z", "+00:00"))
        except Exception:
            pass
        posted_date = posted_dt.strftime("%b %d") if posted_dt else ""

        badges_html = (
            _source_badge(source)
            + _work_badge(work_type)
            + _exp_badge(exp)
        )
        if is_vendor:
            badges_html += _vendor_badge(vendor_name)

        match_info = job_scores.get(job["id"])
        match_chip_html = _score_chip(match_info[1]) if match_info else ""
        company_chip_html = _company_chip(company_stats.get(job["company"], {}))
        h1b_data = h1b_stats.get(job["company"])

        with st.container(border=True):
            col_title, col_chip, col_actions = st.columns([5, 1.6, 2])
            with col_title:
                new_badge = '<span class="badge-new">new</span>' if job["id"] == highlight_id else ""
                st.markdown(
                    f'<div class="job-title">{job["title"]}{new_badge}</div>'
                    f'<div class="job-company">at {job["company"]} {company_chip_html}</div>',
                    unsafe_allow_html=True,
                )
                if is_vendor and client_hint:
                    st.caption(f"Client hint: {client_hint}")
            with col_chip:
                if match_chip_html:
                    st.markdown(
                        f'<div style="display:flex;justify-content:flex-end;align-items:center;height:100%;">{match_chip_html}</div>',
                        unsafe_allow_html=True,
                    )
            with col_actions:
                c1, c2, c3 = st.columns(3)
                # Per-ROW applied state, not just the per-call flag: Browse keeps
                # jobs you applied to during this session visible in place, and
                # those must render as applied (Undo) rather than offering Apply
                # again.
                row_applied = bool(is_applied) or str(job.get("status")) == "applied"
                with c1:
                    if row_applied:
                        st.link_button("Apply ↗", job["apply_url"],
                                       width="stretch",
                                       help="Open posting in new tab")
                    else:
                        # ONE button: marks applied + opens URL in new background tab
                        # (post-rerun JS handles the tab open + focus-back).
                        if st.button("Apply ↗", key=f"{key_prefix}apply_{job['id']}",
                                     width="stretch", type="primary",
                                     help="Marks as applied and opens the posting in a new tab"):
                            set_status(job["id"], "applied")
                            _invalidate_job_caches()
                            # Keep it in place so the group you're working in
                            # doesn't reorder out from under you.
                            st.session_state.setdefault("_just_applied", set()).add(job["id"])
                            st.session_state["_apply_open_url"] = job["apply_url"] or ""
                            st.toast(f"✓ Applied: {job['title']} — {job['company']}")
                            st.rerun()
                with c2:
                    if row_applied:
                        if st.button("Undo", key=f"{key_prefix}undo_{job['id']}",
                                     width="stretch", help="Move back to Browse"):
                            set_status(job["id"], "saved")
                            _invalidate_job_caches()
                            st.session_state.setdefault("_just_applied", set()).discard(job["id"])
                            st.toast("Moved back to Browse.")
                            st.rerun()
                    else:
                        if st.button("Save", key=f"{key_prefix}save_{job['id']}",
                                     help="Save to tracker", width="stretch"):
                            set_status(job["id"], "saved")
                            _invalidate_job_caches()
                            st.toast("Saved!")
                            st.rerun()
                with c3:
                    tailor_key = f"tailor_{job['id']}"
                    if tailor_key not in st.session_state:
                        if st.button("✨ Tailor", key=f"{key_prefix}btn_{tailor_key}",
                                     help="Generate a tailored resume for this job",
                                     width="stretch"):
                            with st.spinner("Tailoring…"):
                                from resume_tailor import tailor_resume
                                result = tailor_resume(dict(job))
                                if result:
                                    st.session_state[tailor_key] = result
                                    st.rerun()
                                else:
                                    st.toast("Upload a resume first!")
                    else:
                        docx_bytes, fname = st.session_state[tailor_key]
                        st.download_button(
                            "⬇ Resume",
                            data=docx_bytes,
                            file_name=fname,
                            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            key=f"{key_prefix}dl_{tailor_key}",
                            width="stretch",
                        )

            status_icon = STATUS_EMOJI.get(job["status"], "")
            st.markdown(
                f'<div class="job-meta">{badges_html} &nbsp;'
                f'📍 {job["location"] or "Remote"} &nbsp;·&nbsp; '
                f'🗓 {posted_date} ({age}) &nbsp;·&nbsp; '
                f'{status_icon} {job["status"].title()}</div>',
                unsafe_allow_html=True,
            )

            if match_info:
                name, score, details = match_info
                matched = details.get("matched_skills", [])
                missing = details.get("missing_skills", [])
                skills_html = "".join(f'<span class="skill-match">{s}</span>' for s in matched[:5])
                skills_html += "".join(f'<span class="skill-gap">⚠ {s}</span>' for s in missing[:2])
                short_name = name.replace("Nandu ", "").replace(".pdf", "").replace(".docx", "")
                st.markdown(
                    f'<div style="margin-top:6px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">'
                    f'<span style="font-size:0.74rem;color:#94a3b8;">📄 <b>{short_name}</b></span>'
                    f'<span style="opacity:0.4;">·</span>{skills_html}</div>',
                    unsafe_allow_html=True,
                )

            st.markdown(_h1b_panel(h1b_data), unsafe_allow_html=True)

            snippet = job.get("description_snippet") or ""
            if snippet:
                with st.expander("Description", expanded=False):
                    st.caption(snippet)


def _parse_posted(series):
    """
    Parse `posted_at` across every ISO shape the sources emit.

    Without an explicit format, pandas 2.x infers ONE format from the first
    non-null value and coerces everything else to NaT. This column holds four
    shapes — with/without microseconds, `+00:00` vs `-04:00` offsets, and a few
    naive values — so on the real table that silently turned 3,870 of 4,339 rows
    into NaT. Those became `days_old = 999` and were dropped by the day filter,
    which is why Browse showed ~11% of the database and Greenhouse (1,760 jobs)
    never appeared at all.
    """
    try:
        out = pd.to_datetime(series, errors="coerce", utc=True, format="ISO8601")
    except (TypeError, ValueError):
        # pandas < 2.0 has no ISO8601 token.
        return pd.to_datetime(series, errors="coerce", utc=True)
    if len(series) and out.isna().all():
        return pd.to_datetime(series, errors="coerce", utc=True)
    return out


def _warn_unparsed_dates(posted_dt, label: str = "jobs"):
    """Surface unreadable dates instead of letting them vanish into days_old=999."""
    try:
        n_bad = int(posted_dt.isna().sum())
    except Exception:
        return
    if n_bad:
        st.caption(f"⚠ {n_bad:,} {label} have an unreadable posted date and are excluded")


# ── Company grouping ─────────────────────────────────────────────────────────
#
# The Browse list had no per-company limit at render time, so a company with 100
# open reqs (Boeing 105, Waymo 102, NVIDIA 100) owned several consecutive pages.
# The fetch-time per_company_cap in aggregator.py does not help — it appends
# overflow rather than dropping it, and runs per fetch while the DB accumulates.
# Diversity at fetch, presentation at render: this is the render half.

def _company_slug(company: str) -> str:
    """Stable, collision-safe id for widget keys. Must not vary by page or sort."""
    return hashlib.sha1((company or "").encode("utf-8", "ignore")).hexdigest()[:10]


def _build_company_groups(filtered, job_scores: dict):
    """One row per company. Fully vectorized — no per-row apply over ~900 rows."""
    score_map = {jid: t[1] for jid, t in job_scores.items()}
    g = filtered.copy()
    g["_score"] = g["id"].map(score_map).fillna(0.0)
    g["_scored"] = g["id"].isin(score_map)
    g["_remote"] = g["work_type"] == "Remote"
    agg = {
        "roles": ("id", "count"),
        "best_score": ("_score", "max"),
        "n_scored": ("_scored", "sum"),
        "newest_days": ("days_old", "min"),
        "oldest_days": ("days_old", "max"),
        "n_remote": ("_remote", "sum"),
        "n_sources": ("source", "nunique"),
    }
    if "posted_ts" in g.columns:
        agg["newest_ts"] = ("posted_ts", "max")
    return g.groupby("company", sort=False).agg(**agg).reset_index()


def _order_company_groups(groups, sort_by: str):
    """Order companies. Returns (df, note). Always ends in `company` so it's total."""
    note = ""
    if groups.empty:
        return groups, note

    if sort_by == "✨ Best match" and groups["n_scored"].sum() == 0:
        note = ("No resume scores available — companies sorted by newest instead. "
                "Add a resume on the Resumes page to rank by match.")
        sort_by = "🆕 Newest"

    if sort_by == "✨ Best match":
        cols, asc = ["best_score", "newest_days", "roles", "company"], [False, True, False, True]
    elif sort_by == "🏢 Most roles":
        cols, asc = ["roles", "best_score", "newest_days", "company"], [False, False, True, True]
    elif sort_by == "🕒 Oldest":
        cols, asc = ["oldest_days", "company"], [False, True]
    else:  # Newest
        cols, asc = ["newest_days", "best_score", "company"], [True, False, True]
    return groups.sort_values(cols, ascending=asc, kind="mergesort").reset_index(drop=True), note


def _group_header_html(row, company_stats: dict, h1b_stats: dict) -> str:
    """Company summary line. Inline styles — _build_css is cached and already ~30KB."""
    company = row.company
    bits = [f'<span style="font-weight:700;font-size:1.05rem;">{company}</span>',
            f'<span style="opacity:.75;">{int(row.roles)} '
            f'{"role" if int(row.roles) == 1 else "roles"}</span>']
    # Only show a match chip when something in the group was actually scored —
    # otherwise every unscored company reads as a misleading "0% match".
    if int(row.n_scored) > 0 and float(row.best_score) > 0:
        bits.append(_score_chip(float(row.best_score)))
    cs = company_stats.get(company)
    if cs:
        bits.append(_company_chip(cs))
    h = h1b_stats.get(company)
    if h:
        bits.append(_h1b_chip(h))
    newest_ts = getattr(row, "newest_ts", None)
    if newest_ts is not None and pd.notna(newest_ts):
        try:
            bits.append(f'<span style="opacity:.6;">newest {_rel_time(newest_ts.isoformat())}</span>')
        except Exception:
            pass
    if int(row.n_remote) > 0:
        bits.append(f'<span style="opacity:.6;">{int(row.n_remote)} remote</span>')
    return ('<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;">'
            + " ".join(bits) + "</div>")


def _render_company_group(company, row, jobs_df, job_scores, company_stats, h1b_stats,
                          is_open: bool, show_all: bool, key_prefix: str = "b_",
                          inner_cap: int = 10):
    """
    One collapsed company row.

    Uses a button + bordered container rather than st.expander on purpose:
    _render_job_cards already renders st.expander("Description") inside every
    card, and Streamlit expanders cannot nest. A button also means WE own the
    open/closed state, so it survives pagination — Streamlit garbage-collects
    widget state for widgets not rendered on a rerun.
    """
    slug = _company_slug(company)
    with st.container(border=True):
        c_head, c_btn = st.columns([5, 1.2])
        with c_head:
            st.markdown(_group_header_html(row, company_stats, h1b_stats),
                        unsafe_allow_html=True)
        with c_btn:
            label = "Hide" if is_open else f"View {int(row.roles)} ↓"
            if st.button(label, key=f"{key_prefix}grp_{slug}", width="stretch"):
                open_set = st.session_state.setdefault("_browse_open_cos", set())
                open_set.symmetric_difference_update({company})
                st.rerun()

        if not is_open:
            return

        shown = jobs_df if show_all else jobs_df.head(inner_cap)
        _render_job_cards(shown, job_scores, company_stats, h1b_stats,
                          key_prefix=key_prefix)
        if len(jobs_df) > inner_cap and not show_all:
            if st.button(f"Show all {len(jobs_df)} roles at {company}",
                         key=f"{key_prefix}all_{slug}", width="stretch"):
                st.session_state.setdefault("_browse_showall_cos", set()).add(company)
                st.rerun()


def _pager(page: int, total_pages: int, label: str):
    """Shared prev/next control. `label` describes the current slice."""
    if total_pages <= 1:
        return
    st.markdown("---")
    cp, ci, cn = st.columns([1, 3, 1])
    with cp:
        if page > 0 and st.button("← Prev", key="pg_prev", width="stretch"):
            st.session_state["_browse_page"] = page - 1
            st.rerun()
    with ci:
        st.markdown(f'<div class="page-info">{label}</div>', unsafe_allow_html=True)
    with cn:
        if page < total_pages - 1 and st.button("Next →", key="pg_next", width="stretch"):
            st.session_state["_browse_page"] = page + 1
            st.rerun()


def _browse_flat_view(filtered, job_scores, company_stats, h1b_stats,
                      resumes, resumes_key, page_size: int):
    """The original ungrouped card list, paginated by job."""
    page = st.session_state.get("_browse_page", 0)
    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    page = min(page, total_pages - 1)
    page_df = filtered.iloc[page * page_size: (page + 1) * page_size]

    # Lazy: score & H1B-resolve only the visible page when not already done globally.
    page_scores = dict(job_scores)
    page_h1b = dict(h1b_stats)
    if resumes and not page_df.empty:
        for _, j in page_df.iterrows():
            if j["id"] not in page_scores:
                ms = cached_match_for_job(
                    j["id"], j["title"], j.get("description_snippet") or "",
                    j["company"], resumes_key,
                )
                if ms:
                    page_scores[j["id"]] = ms
    for c in page_df["company"].dropna().unique():
        if c not in page_h1b:
            s = cached_h1b_for_company(c)
            if s:
                page_h1b[c] = s

    _render_job_cards(page_df, page_scores, company_stats, page_h1b, key_prefix="b_")
    _pager(page, total_pages,
           f"Page {page + 1} of {total_pages} · "
           f"{page * page_size + 1}–{min((page + 1) * page_size, len(filtered))} "
           f"of {len(filtered)} jobs")


def _browse_grouped_view(filtered, job_scores, company_stats, h1b_stats,
                         resumes, resumes_key, sort_by: str, per_page: int):
    """
    One collapsed row per company, paginated by COMPANY.

    This is what stops a single employer owning several consecutive pages:
    page 1 now shows `per_page` distinct companies rather than `per_page` reqs
    from whichever company happened to sort first.
    """
    if filtered.empty:
        _render_job_cards(filtered, job_scores, company_stats, h1b_stats, key_prefix="b_")
        return

    groups, order_note = _order_company_groups(
        _build_company_groups(filtered, job_scores), sort_by)
    if order_note:
        st.caption(f"ℹ️ {order_note}")

    total_pages = max(1, (len(groups) + per_page - 1) // per_page)
    page = min(st.session_state.get("_browse_page", 0), total_pages - 1)
    page_groups = groups.iloc[page * per_page: (page + 1) * per_page]
    page_cos = page_groups["company"].tolist()

    open_set = st.session_state.setdefault("_browse_open_cos", set())
    showall = st.session_state.setdefault("_browse_showall_cos", set())
    # A page holding a single company is pointless to collapse.
    if len(page_cos) == 1:
        open_set.add(page_cos[0])
    open_cos = [c for c in page_cos if c in open_set]

    c_exp, c_col, _sp = st.columns([1.2, 1.2, 4])
    with c_exp:
        if st.button("Expand all", key="b_grp_expand_all", width="stretch"):
            open_set.update(page_cos)
            st.rerun()
    with c_col:
        if st.button("Collapse all", key="b_grp_collapse_all", width="stretch"):
            open_set.difference_update(page_cos)
            st.rerun()

    # Score / H1B-resolve ONLY what is actually expanded. All collapsed ⇒ no work.
    page_scores = dict(job_scores)
    if resumes and open_cos:
        open_jobs = filtered[filtered["company"].isin(open_cos)]
        for _, j in open_jobs.iterrows():
            if j["id"] not in page_scores:
                ms = cached_match_for_job(
                    j["id"], j["title"], j.get("description_snippet") or "",
                    j["company"], resumes_key,
                )
                if ms:
                    page_scores[j["id"]] = ms

    # Header chips need H1B for the page's companies only — cached_h1b_for_company
    # is get_cached_only, so this never makes an HTTP request.
    page_h1b = dict(h1b_stats)
    for c in page_cos:
        if c not in page_h1b:
            s = cached_h1b_for_company(c)
            if s:
                page_h1b[c] = s

    by_company = {c: d for c, d in filtered[filtered["company"].isin(page_cos)].groupby("company")}
    for row in page_groups.itertuples(index=False):
        _render_company_group(
            row.company, row, by_company.get(row.company, filtered.head(0)),
            page_scores, company_stats, page_h1b,
            is_open=row.company in open_set,
            show_all=row.company in showall,
            key_prefix="b_",
        )

    lo = page * per_page + 1
    hi = min((page + 1) * per_page, len(groups))
    _pager(page, total_pages,
           f"Page {page + 1} of {total_pages} · companies {lo}–{hi} of {len(groups)} "
           f"· {len(filtered)} jobs")


def _sort_jobs(filtered, sort_by: str, job_scores: dict):
    """
    Sort the job list deterministically. Returns (df, note).

    Two bugs this replaces:
      * "Best match" used to be guarded by `and job_scores`, so with no resumes
        loaded the branch was skipped entirely and the list stayed in raw SQL
        order while the UI still claimed to be ranking by match. It now falls
        back to Newest and returns a `note` the caller shows.
      * Date sorts ordered on the integer `days_old` alone, so every job posted
        the same day tied and pandas' unstable quicksort reshuffled them on
        every rerun. `id` is the primary key, so including it makes the sort key
        total and the order reproducible.
    """
    note = ""
    if filtered.empty:
        return filtered, note

    if sort_by == "✨ Best match":
        if job_scores:
            score_map = {jid: t[1] for jid, t in job_scores.items()}
            return (
                filtered.assign(_score=filtered["id"].map(score_map).fillna(0.0))
                .sort_values(["_score", "days_old", "id"],
                             ascending=[False, True, True], kind="mergesort")
                .drop(columns="_score")
                .reset_index(drop=True)
            ), note
        note = ("No resume scores available — sorted by newest instead. "
                "Add a resume on the Resumes page to rank by match.")
        sort_by = "🆕 Newest"

    ascending = sort_by != "🕒 Oldest"
    cols = ["days_old", "id"]
    if "posted_ts" in filtered.columns:
        cols = ["days_old", "posted_ts", "id"]
        asc = [ascending, not ascending, True]
    else:
        asc = [ascending, True]
    return filtered.sort_values(cols, ascending=asc, kind="mergesort",
                                na_position="last").reset_index(drop=True), note


def page_browse():
    st.markdown('<p class="gradient-header">🔍 Browse Jobs</p>', unsafe_allow_html=True)
    st.markdown('<p class="page-subtitle">Filtered tech roles, ranked by match against your resumes.</p>',
                unsafe_allow_html=True)

    # ── Search + sort row ──
    col_search, col_sort, col_group = st.columns([3, 1.2, 1])
    with col_search:
        search_query = st.text_input("Search", placeholder="🔎  Python, React, remote, Stripe…",
                                      key="search_input", label_visibility="collapsed")
    with col_sort:
        sort_by = st.selectbox("Sort", ["✨ Best match", "🆕 Newest", "🕒 Oldest", "🏢 Most roles"],
                                key="sort_by", label_visibility="collapsed")
    with col_group:
        group_mode = st.toggle("Group by company", value=True, key="browse_group_mode",
                               help="One row per company so a single employer with 100 open "
                                    "roles can't fill the whole page")

    if search_query:
        all_jobs = cached_search_jobs(search_query)
    else:
        all_jobs = cached_all_jobs()

    if not all_jobs:
        st.markdown("""
        <div style="text-align:center;padding:60px 20px;opacity:0.7;">
          <div style="font-size:3rem;">🗂</div>
          <h3 style="margin:8px 0;">No jobs yet</h3>
          <p>Click <b>🔄 Fetch New Jobs</b> in the sidebar to pull the latest postings.</p>
        </div>
        """, unsafe_allow_html=True)
        return

    df = _ensure_vendor_columns(pd.DataFrame(all_jobs))

    # Sidebar filters
    with st.sidebar:
        st.subheader("Filters")
        days_filter = st.slider("Posted within (days)", 1, 14, 5)
        sources = sorted(df["source"].dropna().unique().tolist())
        sel_sources = st.multiselect("Source", sources, default=sources)
        experience_levels = sorted(df["experience_level"].dropna().unique().tolist())
        sel_exp = st.multiselect("Experience Level", experience_levels, default=experience_levels)
        work_types = sorted(df["work_type"].dropna().unique().tolist())
        sel_work = st.multiselect("Work Type", work_types, default=work_types)
        show_saved_only = st.checkbox("Show saved only", value=False)
        min_match = st.slider("Min match score", 0, 100, 0, step=5,
                               help="Only show jobs where best resume matches at least this %")
        hide_ghost = st.checkbox("Hide ghost / single postings", value=False,
                                  help="Hide companies with only 1 role and no recent activity")
        only_h1b_sponsors = st.checkbox("Only H1B sponsors", value=False,
                                          help="Only show companies with at least 1 H1B filing on record")
        include_vendors = st.checkbox("Include vendor postings", value=False,
                                      help="Vendor and staffing-company roles also appear on the Vendors page")

    now = datetime.now(timezone.utc)

    # Vectorized days-old: ~50x faster than per-row apply for typical 200-row DataFrames.
    posted_dt = _parse_posted(df["posted_at"])
    days_delta = (now - posted_dt).dt.days
    df["days_old"] = days_delta.fillna(999).astype(int)
    # Keep the real timestamp: sources emit mixed ISO shapes (…Z, …+00:00, naive),
    # so the raw string sorts wrong, and `days_old` alone ties every same-day job.
    df["posted_ts"] = posted_dt
    company_stats = cached_company_stats()
    resumes = cached_load_resumes()
    resumes_key = scorer_cache_key(resumes)

    # ── Split: applied vs browse ──
    df_applied = df[df["status"] == "applied"].reset_index(drop=True)
    applied_count = len(df_applied)

    # ── Browse filter ──
    mask = pd.Series([True] * len(df))
    mask &= df["days_old"] <= days_filter
    if sel_sources:
        mask &= df["source"].isin(sel_sources)
    if sel_exp:
        mask &= df["experience_level"].isin(sel_exp)
    if sel_work:
        mask &= df["work_type"].isin(sel_work)
    if show_saved_only:
        mask &= df["status"] == "saved"
    if not include_vendors:
        mask &= df["is_vendor"] != 1
    # Keep jobs you applied to during THIS session visible where they are.
    # Dropping them immediately made the company's best job disappear, which
    # lowered that group's match score and teleported the whole group off the
    # page you were working on. They render as applied (with Undo) and clear on
    # the next fetch/filter change.
    just_applied = st.session_state.setdefault("_just_applied", set())
    mask &= (df["status"] != "applied") | df["id"].isin(just_applied)
    filtered = df[mask].reset_index(drop=True)

    # ── Match scores — only compute eagerly when filter or sort needs them ──
    # Otherwise scores are computed lazily for the visible page after pagination.
    need_all_scores = bool(resumes) and (sort_by == "✨ Best match" or min_match > 0)
    job_scores: dict[str, tuple[str, float, dict]] = {}
    if resumes and not filtered.empty:
        sub = filtered[["id", "title", "description_snippet", "company"]].fillna("")
        rows = tuple(sub.itertuples(index=False, name=None))
        if need_all_scores:
            with st.spinner(f"Scoring {len(filtered):,} jobs against your resumes…"):
                job_scores = cached_scores_for_jobs(rows, resumes_key)
        else:
            # Free: memo/SQLite hits only, no scoring. Gives company headers a
            # match chip and makes "High match" a real number on date sorts.
            job_scores = cached_scores_for_jobs(rows, resumes_key, compute=False)

    if min_match > 0 and job_scores:
        kept_ids = [jid for jid, (_n, score, _d) in job_scores.items()
                    if int(score * 100) >= min_match]
        filtered = filtered[filtered["id"].isin(kept_ids)].reset_index(drop=True)

    if hide_ghost:
        # Vectorized map, not per-row apply — this runs over ~900 rows every rerun.
        vel_map = {c: (s or {}).get("velocity") for c, s in company_stats.items()}
        filtered = filtered[
            ~filtered["company"].map(vel_map).isin(("ghost", "single"))
        ].reset_index(drop=True)

    # ── H1B sponsorship signals — cached only (no blocking HTTP on render) ──
    # Only resolve H1B for companies we actually need: either the sponsor filter is on
    # (need all companies), or render-time (just the visible page — done below).
    from h1b_lookup import prefetch_companies
    h1b_stats: dict[str, dict] = {}
    if only_h1b_sponsors:
        all_companies = sorted(filtered["company"].dropna().unique().tolist())
        for c in all_companies:
            s = cached_h1b_for_company(c)
            if s:
                h1b_stats[c] = s
        h1b_total = {c: (s or {}).get("total", 0) or 0 for c, s in h1b_stats.items()}
        filtered = filtered[
            filtered["company"].map(h1b_total).fillna(0) > 0
        ].reset_index(drop=True)

    # ── Sort ──
    filtered, sort_note = _sort_jobs(filtered, sort_by, job_scores)

    # ── Hero stats row ──
    # Every number here reads from `filtered`, i.e. what you can actually browse.
    # These used to read from `df` (the whole table), which is why the header said
    # "of 4130 total" next to a list that could only ever show a few hundred, and
    # why Remote % never moved when you changed a filter.
    visible = len(filtered)
    company_count = int(filtered["company"].nunique()) if visible else 0
    remote_pct = int((filtered["work_type"] == "Remote").sum() / visible * 100) if visible else 0

    high_match = None
    if job_scores:
        # Intersect with the FINAL filtered set. The job_scores snapshot is taken
        # before min-match / hide-ghost / H1B run, so without this it counts jobs
        # that are no longer in the list.
        live_ids = set(filtered["id"])
        high_match = sum(1 for jid, (_n, s, _d) in job_scores.items()
                         if jid in live_ids and s >= 0.7)

    st.markdown(
        f'<div style="font-size:1.35rem;font-weight:700;margin:2px 0 2px 0;">'
        f'{visible:,} jobs · {company_count:,} companies</div>',
        unsafe_allow_html=True,
    )
    st.caption(f"under current filters — {len(df):,} jobs from "
               f"{df['company'].nunique():,} companies in the database")
    _warn_unparsed_dates(posted_dt)
    if sort_note:
        st.caption(f"ℹ️ {sort_note}")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Remote %", f"{remote_pct}%")
    if high_match is not None:
        m2.metric("High match", f"{high_match:,}",
                  help="Jobs with ≥70% resume match, after all filters")
    else:
        m2.metric("High match", "—", help="Sort by ✨ Best match or set Min match score to compute")
    m3.metric("Sources", f"{filtered['source'].nunique() if visible else 0}")
    m4.metric("Saved", f"{int((filtered['status'] == 'saved').sum()) if visible else 0}")

    # Source pill row (compact) — also from `filtered`, so it matches the list.
    source_counts = filtered["source"].value_counts() if visible else pd.Series(dtype=int)
    pills_html = " ".join(
        f'<span class="stat-pill">{_source_badge(src)} {cnt}</span>'
        for src, cnt in source_counts.items()
    )
    st.markdown(f'<div style="margin:14px 0 6px 0;">{pills_html}</div>', unsafe_allow_html=True)

    # Compute "uncached" via one batched cache-set query (not one lookup per company).
    visible_companies = sorted(filtered["company"].dropna().unique().tolist())
    h1b_known = cached_h1b_company_set()
    uncached = [c for c in visible_companies if c not in h1b_known]

    # H1B prefetch banner — non-blocking, opt-in
    if uncached:
        col_msg, col_btn = st.columns([4, 1])
        with col_msg:
            st.markdown(
                f'<div class="h1b-prefetch-banner">'
                f'<span>🛂 H1B sponsorship data not yet loaded for '
                f'<b>{len(uncached)}</b> {"company" if len(uncached) == 1 else "companies"}</span>'
                f'</div>',
                unsafe_allow_html=True,
            )
        with col_btn:
            if st.button("Load H1B data", width="stretch", key="prefetch_h1b"):
                with st.spinner(f"Looking up sponsorship history…"):
                    fetched = prefetch_companies(uncached, max_workers=12)
                    h1b_stats.update(fetched)
                cached_h1b_for_company.clear()
                cached_h1b_company_set.clear()
                st.rerun()

    # ── Tabs ──
    applied_label = f"📤 Applied ({applied_count})" if applied_count else "📤 Applied"


    tab_browse, tab_applied = st.tabs(["🔍 Browse", applied_label])

    with tab_browse:
        PAGE_SIZE = 12
        # Grouping is wrong for a narrow search: 6 results across 6 companies
        # would become 6 collapsed rows that each need a click. Flatten those.
        effective_group = group_mode and not (search_query and len(filtered) <= PAGE_SIZE)

        # Reset paging + expansion when the result set changes. The multiselects
        # are tuple(sorted(...)) because st.multiselect preserves CLICK order, so
        # the old list repr changed when you merely reordered the same choices —
        # which spuriously reset the page.
        filter_sig = "|".join(map(str, [
            search_query, days_filter,
            tuple(sorted(sel_sources)), tuple(sorted(sel_exp)), tuple(sorted(sel_work)),
            show_saved_only, include_vendors, min_match, hide_ghost, only_h1b_sponsors,
            sort_by, effective_group,
        ]))
        if st.session_state.get("_browse_sig") != filter_sig:
            st.session_state["_browse_sig"] = filter_sig
            st.session_state["_browse_page"] = 0
            st.session_state["_browse_open_cos"] = set()
            st.session_state["_browse_showall_cos"] = set()

        if effective_group:
            _browse_grouped_view(filtered, job_scores, company_stats, h1b_stats,
                                 resumes, resumes_key, sort_by, PAGE_SIZE)
        else:
            _browse_flat_view(filtered, job_scores, company_stats, h1b_stats,
                              resumes, resumes_key, PAGE_SIZE)

    with tab_applied:
        # Score & H1B-resolve only when applied tab actually has rows.
        applied_scores: dict[str, tuple[str, float, dict]] = {}
        applied_h1b: dict[str, dict] = {}
        if not df_applied.empty:
            if resumes:
                for _, j in df_applied.iterrows():
                    ms = cached_match_for_job(
                        j["id"], j["title"], j.get("description_snippet") or "",
                        j["company"], resumes_key,
                    )
                    if ms:
                        applied_scores[j["id"]] = ms
            for c in df_applied["company"].dropna().unique():
                s = cached_h1b_for_company(c)
                if s:
                    applied_h1b[c] = s
        _render_job_cards(df_applied, applied_scores, company_stats, applied_h1b,
                          key_prefix="a_", is_applied=True, highlight_id="")


def _flush_apply_url():
    """
    Open a pending posting URL in a background tab.

    Lives at module level and is called from main() after the page dispatch.
    It used to sit inside page_browse, but the Apply button that sets
    _apply_open_url is in _render_job_cards, which Vendors and Applied also
    use — so clicking Apply there marked the job applied and opened nothing,
    then fired a stale URL on the next visit to Browse.
    """
    # After Apply click: open the posting URL in a new BACKGROUND tab.
    # Strategy: dispatch a synthetic Ctrl+Click on a hidden anchor in the parent
    # document. Browsers honor the modifier key on a programmatic click of an
    # <a target="_blank"> element the same way they do for a real Ctrl+Click —
    # the new tab opens without stealing focus. Falls back to window.open with
    # an aggressive focus-back retry if the synthetic event is rejected.
    apply_url_to_open = st.session_state.pop("_apply_open_url", None)
    if apply_url_to_open:
        import json as _json
        safe_url = _json.dumps(apply_url_to_open)
        _nonce = int(time.time() * 1000)
        st.components.v1.html(f"""
        <script>
        (function(_n) {{
            var url = {safe_url};
            if (!url) return;
            var pWin = window.parent;
            var pDoc = pWin.document;

            // 1. Build a hidden <a target="_blank"> in the parent document.
            var a = pDoc.createElement('a');
            a.href = url;
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
            a.style.cssText = 'position:fixed;left:-9999px;top:-9999px;width:0;height:0;opacity:0';
            pDoc.body.appendChild(a);

            // 2. Dispatch a synthetic MouseEvent with ctrl+meta held. Browsers
            //    that respect the modifier keys on programmatic clicks (Chrome,
            //    Edge, recent Firefox) will open the link in a background tab.
            var evt;
            try {{
                evt = new pWin.MouseEvent('click', {{
                    bubbles: true, cancelable: true, view: pWin,
                    button: 0, buttons: 1,
                    ctrlKey: true, metaKey: true, shiftKey: false, altKey: false,
                }});
            }} catch(e) {{
                evt = pDoc.createEvent('MouseEvents');
                evt.initMouseEvent('click', true, true, pWin, 0, 0, 0, 0, 0,
                                   true, false, false, true, 0, null);
            }}
            var opened = a.dispatchEvent(evt);

            // 3. If the synthetic-modifier click was suppressed, fall back to
            //    window.open() and force-blur the result. We omit 'noopener'
            //    from the features string here so we can still call blur on the
            //    returned window — we null out w.opener immediately for safety.
            if (!opened || evt.defaultPrevented) {{
                var w = pWin.open(url, '_blank');
                if (w) {{
                    try {{ w.blur(); }} catch(e) {{}}
                    try {{ w.opener = null; }} catch(e) {{}}
                }}
            }}

            // 4. Clean up anchor and stamp focus back on the Streamlit window
            //    on the next tick (after any browser tab-focus default).
            setTimeout(function() {{
                try {{ a.remove(); }} catch(e) {{}}
                try {{ pWin.focus(); }} catch(e) {{}}
                try {{ window.focus(); }} catch(e) {{}}
            }}, 0);
        }})({_nonce});
        </script>
        """, height=0)


def page_vendors():
    st.markdown('<p class="gradient-header">Vendors</p>', unsafe_allow_html=True)
    st.markdown(
        '<p class="page-subtitle">Staffing, consulting, and implementation partners posting roles for end clients.</p>',
        unsafe_allow_html=True,
    )

    all_jobs = cached_all_jobs()
    if not all_jobs:
        st.markdown("""
        <div style="text-align:center;padding:60px 20px;opacity:0.7;">
          <h3 style="margin:8px 0;">No vendor jobs yet</h3>
          <p>Click <b>Fetch New Jobs</b> in the sidebar to pull direct and vendor postings.</p>
        </div>
        """, unsafe_allow_html=True)
        return

    df = _ensure_vendor_columns(pd.DataFrame(all_jobs))
    vendor_mask = df["is_vendor"] == 1
    if not vendor_mask.any():
        vendor_mask = df.apply(lambda row: is_vendor_posting(row.to_dict()), axis=1)
    vendor_df = df[vendor_mask].copy()

    if vendor_df.empty:
        st.info("No vendor-tagged postings yet. Fetch new jobs to populate this page.")
        return

    vendor_df["vendor_display"] = vendor_df["vendor_name"].astype(str).str.strip()
    vendor_df.loc[vendor_df["vendor_display"] == "", "vendor_display"] = vendor_df["company"]

    posted_dt = _parse_posted(vendor_df["posted_at"])
    vendor_df["days_old"] = (
        datetime.now(timezone.utc) - posted_dt
    ).dt.days.fillna(999).astype(int)

    col_search, col_sort, col_days = st.columns([2.2, 1, 1])
    with col_search:
        search_query = st.text_input(
            "Search vendors",
            placeholder="Java, React, KPMG, Robert Half, Dallas...",
            key="vendor_search",
            label_visibility="collapsed",
        )
    with col_sort:
        sort_by = st.selectbox(
            "Sort vendors",
            ["Newest", "Vendor", "Company", "Client hint"],
            key="vendor_sort",
            label_visibility="collapsed",
        )
    with col_days:
        days_filter = st.slider("Days", 1, 30, 14, key="vendor_days")

    vendors = sorted(vendor_df["vendor_display"].dropna().unique().tolist())
    sources = sorted(vendor_df["source"].dropna().unique().tolist())
    work_types = sorted(vendor_df["work_type"].dropna().unique().tolist())

    f1, f2, f3, f4 = st.columns(4)
    with f1:
        sel_vendors = st.multiselect("Vendor", vendors, default=vendors, key="vendor_filter")
    with f2:
        sel_sources = st.multiselect("Source", sources, default=sources, key="vendor_source_filter")
    with f3:
        sel_work = st.multiselect("Work Type", work_types, default=work_types, key="vendor_work_filter")
    with f4:
        hide_applied = st.checkbox("Hide applied", value=True, key="vendor_hide_applied")

    mask = vendor_df["days_old"] <= days_filter
    if sel_vendors:
        mask &= vendor_df["vendor_display"].isin(sel_vendors)
    if sel_sources:
        mask &= vendor_df["source"].isin(sel_sources)
    if sel_work:
        mask &= vendor_df["work_type"].isin(sel_work)
    if hide_applied:
        mask &= vendor_df["status"] != "applied"
    if search_query:
        q = search_query.lower()
        search_cols = ["vendor_display", "company", "title", "location", "client_hint", "description_snippet"]
        search_mask = pd.Series([False] * len(vendor_df), index=vendor_df.index)
        for col in search_cols:
            if col in vendor_df.columns:
                search_mask |= vendor_df[col].astype(str).str.lower().str.contains(q, regex=False, na=False)
        mask &= search_mask

    filtered = vendor_df[mask].copy()

    if sort_by == "Newest":
        filtered = filtered.sort_values("days_old", ascending=True)
    elif sort_by == "Vendor":
        filtered = filtered.sort_values(["vendor_display", "days_old"], ascending=[True, True])
    elif sort_by == "Company":
        filtered = filtered.sort_values(["company", "days_old"], ascending=[True, True])
    elif sort_by == "Client hint":
        filtered = filtered.sort_values(["client_hint", "days_old"], ascending=[True, True])
    filtered = filtered.reset_index(drop=True)

    total_vendor = len(vendor_df)
    visible = len(filtered)
    vendor_count = vendor_df["vendor_display"].nunique()
    client_hint_count = vendor_df["client_hint"].astype(str).str.strip().replace("", pd.NA).nunique()
    remote_pct = int((vendor_df["work_type"] == "Remote").sum() / total_vendor * 100) if total_vendor else 0

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Visible", f"{visible}", delta=f"of {total_vendor} vendor jobs")
    m2.metric("Vendors", f"{vendor_count}")
    m3.metric("Client hints", f"{client_hint_count}")
    m4.metric("Remote %", f"{remote_pct}%")

    tab_jobs, tab_summary = st.tabs(["Vendor jobs", "Vendor summary"])

    with tab_summary:
        summary = (
            vendor_df.groupby("vendor_display")
            .agg(
                Roles=("id", "count"),
                New_7d=("days_old", lambda s: int((s <= 7).sum())),
                Sources=("source", "nunique"),
                Client_Hints=("client_hint", lambda s: len({x for x in s.astype(str).str.strip() if x})),
            )
            .sort_values(["Roles", "New_7d"], ascending=[False, False])
        )
        st.dataframe(summary, width="stretch", height=360)

        source_counts = vendor_df["source"].value_counts()
        pills_html = " ".join(
            f'<span class="stat-pill">{_source_badge(src)} {cnt}</span>'
            for src, cnt in source_counts.items()
        )
        st.markdown(f'<div style="margin:14px 0 6px 0;">{pills_html}</div>', unsafe_allow_html=True)

    with tab_jobs:
        company_stats = cached_company_stats()
        resumes = cached_load_resumes()
        resumes_key = scorer_cache_key(resumes)

        PAGE_SIZE = 12
        filter_sig = f"{search_query}|{sort_by}|{days_filter}|{sel_vendors}|{sel_sources}|{sel_work}|{hide_applied}"
        if st.session_state.get("_vendor_sig") != filter_sig:
            st.session_state["_vendor_sig"] = filter_sig
            st.session_state["_vendor_page"] = 0

        page = st.session_state.get("_vendor_page", 0)
        total_pages = max(1, (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages - 1)
        page_df = filtered.iloc[page * PAGE_SIZE: (page + 1) * PAGE_SIZE]

        page_scores: dict[str, tuple[str, float, dict]] = {}
        page_h1b: dict[str, dict] = {}
        if resumes and not page_df.empty:
            for _, j in page_df.iterrows():
                ms = cached_match_for_job(
                    j["id"], j["title"], j.get("description_snippet") or "",
                    j["company"], resumes_key,
                )
                if ms:
                    page_scores[j["id"]] = ms
        for c in page_df["company"].dropna().unique():
            s = cached_h1b_for_company(c)
            if s:
                page_h1b[c] = s

        _render_job_cards(page_df, page_scores, company_stats, page_h1b, key_prefix="v_")

        if total_pages > 1:
            st.markdown("---")
            cp, ci, cn = st.columns([1, 3, 1])
            with cp:
                if page > 0 and st.button("Prev", key="vendor_pg_prev", width="stretch"):
                    st.session_state["_vendor_page"] = page - 1
                    st.rerun()
            with ci:
                st.markdown(
                    f'<div class="page-info">Page {page + 1} of {total_pages} '
                    f'- {page * PAGE_SIZE + 1}-{min((page + 1) * PAGE_SIZE, len(filtered))} of {len(filtered)} jobs</div>',
                    unsafe_allow_html=True,
                )
            with cn:
                if page < total_pages - 1 and st.button("Next", key="vendor_pg_next", width="stretch"):
                    st.session_state["_vendor_page"] = page + 1
                    st.rerun()


def _job_card_expander(job: dict, key_prefix: str):
    age = _rel_time(job.get("posted_at", ""))
    source = job.get("source", "")
    source_label = source.replace("_", " ").replace("weworkremotely", "WWR").title()
    label = f"{job['company']} — {job['title']}  ·  📍{job['location'] or 'Remote'}  ·  {age}  [{source_label}]"

    with st.expander(label, expanded=False):
        c1, c2 = st.columns([2, 1])
        with c1:
            new_status = st.selectbox(
                "Status",
                STATUSES,
                index=STATUSES.index(job["status"]) if job["status"] in STATUSES else 0,
                key=f"{key_prefix}_status_{job['id']}",
            )
            notes_val = st.text_area(
                "Notes",
                value=job.get("notes") or "",
                key=f"{key_prefix}_notes_{job['id']}",
                height=80,
            )
        with c2:
            fu_raw = job.get("follow_up_date")
            fu_default = None
            if fu_raw:
                try:
                    fu_default = date.fromisoformat(fu_raw)
                except Exception:
                    pass
            fu_date = st.date_input("Follow-up date", value=fu_default, key=f"{key_prefix}_fu_{job['id']}")

        col_save, col_apply, col_del = st.columns([1, 1, 1])
        with col_save:
            if st.button("Save changes", key=f"{key_prefix}_save_{job['id']}", width="stretch"):
                if new_status != job["status"]:
                    set_status(job["id"], new_status)
                set_notes(job["id"], notes_val)
                set_follow_up(job["id"], fu_date.isoformat() if fu_date else "")
                _invalidate_job_caches()
                st.toast("Saved!")
                st.rerun()
        with col_apply:
            st.link_button("Apply →", job["apply_url"], width="stretch")
        with col_del:
            if st.button("🗑 Remove", key=f"{key_prefix}_del_{job['id']}", width="stretch"):
                delete_job(job["id"])
                _invalidate_job_caches()
                st.toast("Removed.")
                st.rerun()


def page_tracker():
    st.title("📋 Application Tracker")

    stats = cached_funnel_stats()
    counts = stats["counts"]

    m1, m2, m3, m4, m5, m6, m7 = st.columns(7)
    m1.metric("Total", stats["total"])
    m2.metric("Saved", counts.get("saved", 0))
    m3.metric("Applied", counts.get("applied", 0))
    m4.metric("Interview", counts.get("interview", 0))
    m5.metric("Rejected", counts.get("rejected", 0))
    m6.metric("Offer", counts.get("offer", 0))
    m7.metric("Response Rate", f"{stats['response_rate']}%")

    st.divider()

    # Pipeline funnel visualization
    funnel_order = ["saved", "applied", "interview", "offer", "rejected"]
    funnel_data = pd.DataFrame({
        "Stage": [s.title() for s in funnel_order],
        "Jobs": [counts.get(s, 0) for s in funnel_order],
    })
    funnel_data = funnel_data.set_index("Stage")

    st.markdown("##### Application Pipeline")
    st.bar_chart(funnel_data, width="stretch", height=160)
    st.divider()

    # Two-column top-row: Saved | Applied
    col_saved, col_applied = st.columns(2)
    with col_saved:
        jobs = cached_jobs_by_status("saved")
        _stage_header("Saved", len(jobs), "saved")
        for job in jobs:
            _job_card_expander(job, "saved")

    with col_applied:
        jobs = cached_jobs_by_status("applied")
        _stage_header("Applied", len(jobs), "applied")
        for job in jobs:
            _job_card_expander(job, "applied")

    st.divider()

    # Three-column bottom-row: Interview | Rejected | Offer
    col_int, col_rej, col_off = st.columns(3)
    with col_int:
        jobs = cached_jobs_by_status("interview")
        _stage_header("Interview", len(jobs), "interview")
        for job in jobs:
            _job_card_expander(job, "interview")

    with col_rej:
        jobs = cached_jobs_by_status("rejected")
        _stage_header("Rejected", len(jobs), "rejected")
        for job in jobs:
            _job_card_expander(job, "rejected")

    with col_off:
        jobs = cached_jobs_by_status("offer")
        _stage_header("Offer", len(jobs), "offer")
        for job in jobs:
            _job_card_expander(job, "offer")


def page_follow_ups():
    st.title("⏰ Follow-Ups")

    due = get_due_follow_ups(date.today())
    if not due:
        st.success("Nothing due today! Check back tomorrow.")
        return

    today = date.today().isoformat()
    for job in due:
        fu = job.get("follow_up_date", "")
        overdue = fu and fu < today
        label = f"{'🔴 OVERDUE' if overdue else '🟡 Due today'} — {job['company']}: {job['title']}"
        with st.expander(label, expanded=overdue):
            st.caption(f"Follow-up: {fu}  ·  Status: {job['status']}")
            if job.get("notes"):
                st.info(job["notes"])
            c1, c2 = st.columns(2)
            with c1:
                st.link_button("Apply →", job["apply_url"])
            with c2:
                if st.button("Mark done (clear follow-up)", key=f"fu_done_{job['id']}"):
                    set_follow_up(job["id"], "")
                    _invalidate_job_caches()
                    st.rerun()


def _feed_base_url() -> str:
    url = os.environ.get("FEED_URL", "")
    if not url:
        try:
            import tomllib
            with open(Path(__file__).parent / "feed_config.toml", "rb") as f:
                url = tomllib.load(f).get("feed_url", "")
        except Exception:
            url = ""
    return (url.rstrip("/") + "/") if url else ""


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_feed_json(url: str) -> dict:
    import requests
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    return r.json()


def _feed_record_to_job(r: dict) -> dict:
    """A jobs.json record → the dict shape upsert_jobs expects. Same ids as a local fetch."""
    return {
        "id": r["id"], "company": r.get("company") or "", "title": r.get("title") or "",
        "location": r.get("location") or "", "apply_url": r.get("apply_url") or "",
        "posted_at": r.get("posted_at") or datetime.now(timezone.utc).isoformat(),
        "source": r.get("source") or "feed", "experience_level": r.get("experience_level") or "Mid",
        "work_type": r.get("work_type") or "Onsite", "description_snippet": r.get("snippet") or "",
        "salary_min": r.get("salary_min"), "salary_max": r.get("salary_max"),
        "salary_currency": "USD" if r.get("salary_min") else None,
        "is_vendor": 0, "vendor_name": "", "client_hint": "",
    }


def page_feed_import():
    st.markdown('<p class="gradient-header">📥 Feed Import</p>', unsafe_allow_html=True)
    st.markdown('<p class="page-subtitle">Bring the jobs from the daily feed into your tracker — '
                'tick the ones Muse (or you) actually applied to.</p>', unsafe_allow_html=True)

    base = st.text_input("Feed URL", value=_feed_base_url(), key="feed_import_url",
                         help="The published job-feed page, e.g. https://you.github.io/job-feed/")
    if not base:
        st.info("Set `feed_url` in feed_config.toml (or the FEED_URL env var) to your published feed.")
        return
    base = base.rstrip("/") + "/"

    try:
        dates = _fetch_feed_json(base + "archive/index.json").get("dates", [])
    except Exception:
        dates = []
    if not dates:
        try:
            dates = [_fetch_feed_json(base + "jobs.json").get("date")]
        except Exception as e:
            st.error(f"Couldn't reach the feed at {base} — {e}")
            return
    day = st.selectbox("Day", dates, key="feed_import_day")
    try:
        data = _fetch_feed_json(f"{base}archive/{day}.json")
    except Exception:
        try:
            data = _fetch_feed_json(base + "jobs.json")
        except Exception as e:
            st.error(f"Couldn't load {day}: {e}")
            return
    records = [r for r in data.get("jobs", []) if r.get("id")]
    if not records:
        st.info("No jobs in the feed for that day.")
        return

    local_status = {j["id"]: j.get("status") for j in cached_all_jobs()}
    already = sum(1 for r in records if local_status.get(r["id"]) in ("applied", "interview", "offer", "rejected"))
    m1, m2, m3 = st.columns(3)
    m1.metric("Jobs in feed", len(records))
    m2.metric("Already past 'saved'", already)
    m3.metric("Not in tracker yet", sum(1 for r in records if r["id"] not in local_status))

    select_all = st.checkbox("Tick all", key=f"feed_import_all_{day}",
                             help="Use this when Muse worked through the whole list.")
    df = pd.DataFrame([{
        "Applied": select_all or local_status.get(r["id"]) == "applied",
        "Title": r.get("title"), "Company": r.get("company"),
        "Match": f"{round(float(r.get('match') or 0) * 100)}%",
        "Resume": r.get("use_resume"), "Apply type": r.get("apply_ease"),
        "In tracker": local_status.get(r["id"]) or "—",
        "id": r["id"],
    } for r in records])
    edited = st.data_editor(
        df, hide_index=True, width="stretch", key=f"feed_import_editor_{day}_{select_all}",
        disabled=["Title", "Company", "Match", "Resume", "Apply type", "In tracker", "id"],
        column_config={"Applied": st.column_config.CheckboxColumn("Applied"),
                       "id": None},
    )

    c1, c2 = st.columns(2)
    with c1:
        if st.button("✓ Mark ticked as applied", type="primary", width="stretch"):
            ticked = set(edited.loc[edited["Applied"], "id"])
            # Never pull a job back to "applied" from interview/offer/rejected.
            to_apply = [i for i in ticked if local_status.get(i) not in ("interview", "offer", "rejected")]
            upsert_jobs([_feed_record_to_job(r) for r in records if r["id"] in ticked], notify=False)
            bulk_update_status(to_apply, "applied")
            _invalidate_job_caches()
            st.toast(f"Marked {len(to_apply)} jobs as applied.")
            st.rerun()
    with c2:
        if st.button("Add all to tracker as saved", width="stretch",
                     help="Imports every job on this day without changing any existing status."):
            new = upsert_jobs([_feed_record_to_job(r) for r in records], notify=False)
            _invalidate_job_caches()
            st.toast(f"Added {len(new)} new jobs to the tracker.")
            st.rerun()


def page_resumes():
    st.title("📄 Resume Manager")

    st.markdown("Upload up to 4 resumes (PDF or DOCX). The system will recommend the best match for each job.")

    uploaded_files = st.file_uploader(
        "Upload resumes",
        type=["pdf", "docx"],
        accept_multiple_files=True,
        help="Max 4 files",
    )

    if uploaded_files and len(uploaded_files) > 4:
        st.error("Maximum 4 resumes allowed.")
        return

    if uploaded_files:
        if "saved_resume_names" not in st.session_state:
            st.session_state.saved_resume_names = set()
        for uploaded_file in uploaded_files:
            if uploaded_file.name not in st.session_state.saved_resume_names:
                try:
                    save_resume(uploaded_file)
                    st.session_state.saved_resume_names.add(uploaded_file.name)
                    st.success(f"Saved {uploaded_file.name}")
                except Exception as e:
                    st.error(f"Failed to save {uploaded_file.name}: {e}")

    st.divider()
    st.subheader("Saved Resumes")

    resumes = load_resumes()
    if not resumes:
        st.info("No resumes saved yet. Upload one above.")
        return

    for filename, text in resumes.items():
        col_name, col_del = st.columns([4, 1])
        with col_name:
            with st.expander(f"📄 {filename}", expanded=False):
                st.caption(f"**Preview:** {text[:200]}...")
        with col_del:
            if st.button("🗑", key=f"del_{filename}", help="Delete"):
                delete_resume(filename)
                st.success("Deleted!")
                st.rerun()


def page_analytics():
    st.markdown('<p class="gradient-header">📊 Analytics</p>', unsafe_allow_html=True)

    stats = cached_funnel_stats()
    counts = stats["counts"]

    # ── Key metrics row ──
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Jobs", stats["total"])
    m2.metric("Applied", counts.get("applied", 0))
    m3.metric("Response Rate", f"{stats['response_rate']}%")
    m4.metric("Offer Rate", f"{stats['offer_rate']}%")

    st.divider()

    # ── Source breakdown ──
    col_src, col_loc = st.columns(2)
    with col_src:
        st.markdown("##### Jobs by Source")
        src_data = cached_source_breakdown()
        if src_data:
            df_src = pd.DataFrame(
                {"Source": [s.title() for s in src_data.keys()],
                 "Jobs": list(src_data.values())}
            ).set_index("Source")
            st.bar_chart(df_src, height=250)

    with col_loc:
        st.markdown("##### Work Type Distribution")
        loc_data = cached_location_breakdown()
        if loc_data:
            df_loc = pd.DataFrame(
                {"Type": list(loc_data.keys()),
                 "Jobs": list(loc_data.values())}
            ).set_index("Type")
            st.bar_chart(df_loc, height=250)

    st.divider()

    # ── Experience level breakdown ──
    col_exp, col_funnel = st.columns(2)
    with col_exp:
        st.markdown("##### Experience Levels")
        exp_data = cached_experience_breakdown()
        if exp_data:
            df_exp = pd.DataFrame(
                {"Level": list(exp_data.keys()),
                 "Jobs": list(exp_data.values())}
            ).set_index("Level")
            st.bar_chart(df_exp, height=250)

    with col_funnel:
        st.markdown("##### Application Funnel")
        funnel_order = ["saved", "applied", "interview", "offer", "rejected"]
        funnel_data = pd.DataFrame({
            "Stage": [s.title() for s in funnel_order],
            "Jobs": [counts.get(s, 0) for s in funnel_order],
        }).set_index("Stage")
        st.bar_chart(funnel_data, height=250)

    st.divider()

    # ── Applications per week ──
    trend = get_weekly_trend(weeks=8)
    if trend:
        st.markdown("##### 📅 Applications per Week")
        df_trend = pd.DataFrame(trend)
        df_trend = df_trend.rename(columns={"week_start": "Week", "cnt": "Applications"}).set_index("Week")
        st.bar_chart(df_trend, height=220)
        st.caption("Jobs moved to applied/interview/offer, grouped by week")
        st.divider()

    # ── Salary insights ──
    salary = cached_salary_stats()
    if salary["total_with_salary"] > 0:
        st.markdown(f"##### 💰 Salary Insights  "
                    f"<span style='font-weight:400;color:#94a3b8;font-size:0.85rem;'>"
                    f"{salary['total_with_salary']} jobs with salary data · "
                    f"median ${salary['median']:,}</span>", unsafe_allow_html=True)
        col_hist, col_src = st.columns(2)
        with col_hist:
            mids = salary["midpoints"]
            # Bucket into $20k bins for the histogram
            buckets: dict[str, int] = {}
            for v in mids:
                bucket_lo = (v // 20000) * 20000
                key = f"${bucket_lo // 1000}–${(bucket_lo + 20000) // 1000}k"
                buckets[key] = buckets.get(key, 0) + 1
            df_hist = pd.DataFrame(
                {"Range": list(buckets.keys()), "Jobs": list(buckets.values())}
            ).set_index("Range")
            st.bar_chart(df_hist, height=250)
            st.caption("Distribution of salary midpoints across listed roles")
        with col_src:
            src_avg = salary["by_source_avg"]
            if src_avg:
                df_src_sal = pd.DataFrame(
                    {"Source": [s.title() for s in src_avg.keys()],
                     "Avg Salary ($)": list(src_avg.values())}
                ).set_index("Source")
                st.bar_chart(df_src_sal, height=250)
                st.caption("Average salary midpoint by source")
        st.divider()

    # ── CSV / PDF Export — cached so reruns don't rebuild reports every time ──
    st.markdown("##### 📥 Export Data")
    csv_data = cached_export_csv()
    all_jobs = cached_all_jobs()
    applied_jobs = [j for j in all_jobs if j.get("status") in ("applied", "interview", "offer", "rejected")]

    col_csv, col_pdf_all, col_pdf_applied = st.columns(3)
    if csv_data:
        with col_csv:
            st.download_button(
                "📄 CSV (all jobs)",
                data=csv_data,
                file_name="job_applications.csv",
                mime="text/csv",
                width="stretch",
            )
        with col_pdf_all:
            try:
                pdf_bytes = cached_pdf_report(applied_only=False)
                st.download_button(
                    "📑 PDF (pipeline report)",
                    data=pdf_bytes,
                    file_name=f"pipeline_{date.today().isoformat()}.pdf",
                    mime="application/pdf",
                    width="stretch",
                )
            except ImportError:
                st.caption("Install reportlab to enable PDF export")
        with col_pdf_applied:
            try:
                pdf_bytes = cached_pdf_report(applied_only=True)
                st.download_button(
                    "📑 PDF (applied only)",
                    data=pdf_bytes,
                    file_name=f"applications_{date.today().isoformat()}.pdf",
                    mime="application/pdf",
                    width="stretch",
                    disabled=not applied_jobs,
                )
            except ImportError:
                pass
    else:
        st.caption("No data to export yet.")


def _require_password() -> bool:
    """
    Optional access gate for public hosting. Active only when APP_PASSWORD is
    set in the environment (cloud deployments) — local runs skip it entirely.
    """
    pw = os.environ.get("APP_PASSWORD", "")
    if not pw or st.session_state.get("_authed"):
        return True

    st.markdown("## 🔒 Job Tracker")
    st.caption("This dashboard is private. Enter the access password.")
    entered = st.text_input("Password", type="password", key="_gate_pw")
    if entered:
        if entered == pw:
            st.session_state["_authed"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    return False


def main():
    if not _require_password():
        return

    # Initialize theme preference
    if "dark_mode" not in st.session_state:
        st.session_state.dark_mode = True

    # Inject CSS based on current theme
    _inject_css(dark_mode=st.session_state.dark_mode)
    page = sidebar_nav()

    if page == "🔍 Browse Jobs":
        page_browse()
    elif page == "Vendors":
        page_vendors()
    elif page == "📋 Tracker":
        page_tracker()
    elif page == "📊 Analytics":
        page_analytics()
    elif page == "⏰ Follow-Ups":
        page_follow_ups()
    elif page == "📄 Resumes":
        page_resumes()
    elif page == "📥 Feed Import":
        page_feed_import()

    # Runs whichever page rendered, so Apply works from Vendors and the
    # Applied tab too — not just Browse.
    _flush_apply_url()

    # Attribution footer for sources
    st.sidebar.divider()
    attributions = []
    if cached_source_exists("remoteok"):
        attributions.append("[RemoteOK](https://remoteok.com)")
    if cached_source_exists("weworkremotely"):
        attributions.append("[We Work Remotely](https://weworkremotely.com)")
    if cached_source_exists("themuse"):
        attributions.append("[The Muse](https://www.themuse.com)")
    if cached_source_exists("remotive"):
        attributions.append("[Remotive](https://remotive.com)")
    if cached_source_exists("himalayas"):
        attributions.append("[Himalayas](https://himalayas.app)")
    if attributions:
        st.sidebar.caption("Data from: " + ", ".join(attributions))


if __name__ == "__main__":
    main()
