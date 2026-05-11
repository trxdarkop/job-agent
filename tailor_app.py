"""Standalone Streamlit app for AI resume tailoring — runs on port 8510."""
import re
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv
load_dotenv()

from tracker import get_all_jobs, init_db
from resume_matcher import best_resume, load_resumes
from resume_tailor import tailor_resume, text_to_docx
from dashboard import (
    _inject_css,
    _source_badge,
    _work_badge,
    _exp_badge,
    _rel_time,
)

st.set_page_config(
    page_title="Resume Tailor",
    page_icon="✨",
    layout="wide",
    initial_sidebar_state="expanded",
)

if "dark_mode" not in st.session_state:
    st.session_state.dark_mode = True
if "tailor_cache" not in st.session_state:
    st.session_state.tailor_cache = {}

_inject_css(dark_mode=st.session_state.dark_mode)
init_db()

# ── Sidebar ──────────────────────────────────────────────────────────────────
col_title, col_theme = st.sidebar.columns([8, 1])
with col_title:
    st.title("✨ Resume Tailor")
with col_theme:
    icon = "🌙" if st.session_state.dark_mode else "☀️"
    if st.button(icon, key="theme_toggle", use_container_width=True):
        st.session_state.dark_mode = not st.session_state.dark_mode
        st.rerun()

resumes = load_resumes()
if not resumes:
    st.warning("No resumes uploaded. Open the main Job Tracker (port 8502) → 📄 Resumes and upload yours.")
    st.stop()

all_jobs = get_all_jobs()
if not all_jobs:
    st.info("No jobs in the database. Open the main Job Tracker and click **Fetch New Jobs**.")
    st.stop()

df = pd.DataFrame(all_jobs)

# Sidebar filters
with st.sidebar:
    st.subheader("Filters")
    sources = sorted(df["source"].dropna().unique().tolist())
    sel_sources = st.multiselect("Source", sources, default=sources)
    work_types = sorted(df["work_type"].dropna().unique().tolist())
    sel_work = st.multiselect("Work Type", work_types, default=work_types)
    exp_levels = sorted(df["experience_level"].dropna().unique().tolist())
    sel_exp = st.multiselect("Experience Level", exp_levels, default=exp_levels)

mask = pd.Series([True] * len(df))
if sel_sources:
    mask &= df["source"].isin(sel_sources)
if sel_work:
    mask &= df["work_type"].isin(sel_work)
if sel_exp:
    mask &= df["experience_level"].isin(sel_exp)
filtered = df[mask].reset_index(drop=True)

# ── Main content ──────────────────────────────────────────────────────────────
st.markdown(
    "Select a job and a base resume — Claude rewrites it to match the JD "
    "without inventing experience."
)
st.caption(f"Showing **{len(filtered)}** of **{len(df)}** jobs")

if filtered.empty:
    st.warning("No jobs match the current filters.")
    st.stop()

resume_names = list(resumes.keys())

for _, job in filtered.iterrows():
    job_dict = dict(job)
    source = job_dict["source"]
    work_type = job_dict.get("work_type", "Onsite")
    exp = job_dict.get("experience_level", "Mid")
    age = _rel_time(job_dict["posted_at"])

    badges_html = _source_badge(source) + _work_badge(work_type) + _exp_badge(exp)

    with st.container(border=True):
        col_title, col_link = st.columns([5, 1])
        with col_title:
            st.markdown(
                f"**{job_dict['title']}**  "
                f"<span style='color:#64748b;font-size:0.85rem;'>at {job_dict['company']}</span>",
                unsafe_allow_html=True,
            )
        with col_link:
            st.link_button("Apply", job_dict["apply_url"], use_container_width=True,
                           key=f"link_{job_dict['id']}")

        st.markdown(
            f'{badges_html} &nbsp;<span style="color:#64748b;font-size:0.8rem;">'
            f'📍 {job_dict["location"] or "Remote"} &nbsp;·&nbsp; 🗓 {age}</span>',
            unsafe_allow_html=True,
        )

        snippet = job_dict.get("description_snippet", "")
        if snippet:
            with st.expander("Description", expanded=False):
                st.caption(snippet)

        best = best_resume(job_dict, resumes)
        default_idx = resume_names.index(best[0]) if best else 0

        col_sel, col_btn = st.columns([3, 1])
        with col_sel:
            chosen_resume = st.selectbox(
                "Resume",
                resume_names,
                index=default_idx,
                key=f"sel_{job_dict['id']}",
                label_visibility="collapsed",
            )
        with col_btn:
            tailor_key = f"{job_dict['id']}::{chosen_resume}"
            if st.button("✨ Tailor", key=f"btn_{job_dict['id']}", use_container_width=True):
                with st.spinner(f"Tailoring for {job_dict['title']} at {job_dict['company']}…"):
                    try:
                        text = tailor_resume(job_dict, resumes[chosen_resume])
                        st.session_state.tailor_cache[tailor_key] = text
                    except Exception as e:
                        st.error(f"Error: {e}")

        if tailor_key in st.session_state.tailor_cache:
            tailored_text = st.session_state.tailor_cache[tailor_key]

            with st.expander("Preview tailored resume", expanded=False):
                st.text(tailored_text[:1500] + ("…" if len(tailored_text) > 1500 else ""))

            safe_co = re.sub(r"[^\w]", "_", job_dict["company"])[:20]
            safe_ti = re.sub(r"[^\w]", "_", job_dict["title"])[:20]
            stem = f"resume_{safe_co}_{safe_ti}"

            col_docx, col_txt = st.columns(2)
            with col_docx:
                try:
                    docx_bytes = text_to_docx(tailored_text, job_dict)
                    st.download_button(
                        "⬇ Download DOCX",
                        data=docx_bytes,
                        file_name=f"{stem}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        key=f"docx_{job_dict['id']}",
                        use_container_width=True,
                    )
                except Exception as e:
                    st.warning(f"DOCX error: {e}")
            with col_txt:
                st.download_button(
                    "⬇ Download TXT",
                    data=tailored_text.encode("utf-8"),
                    file_name=f"{stem}.txt",
                    mime="text/plain",
                    key=f"txt_{job_dict['id']}",
                    use_container_width=True,
                )
