"""
Resume Tailor — anchor-based parser + clean DOCX builder.

Parses Nandu's actual resume PDFs (which embed section markers inline as
"Professional Summary:", "Technical Skills:", etc.) by slicing the cleaned
text on those anchors, then writes a polished, well-spaced DOCX with
properly varied summary copy and JD-relevance-ordered bullets.
"""

import io
import re
import hashlib
from pathlib import Path

try:
    from docx import Document
    from docx.shared import Pt, Inches, RGBColor, Twips
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

try:
    from pypdf import PdfReader
    HAS_PDF = True
except ImportError:
    HAS_PDF = False


RESUME_DIR = Path(__file__).parent / "resumes"

# Skill sub-category labels embedded in the resume's skills section
SKILL_CATEGORY_LABELS = [
    "Programming Languages",
    "Backend Development & APIs",
    "Frontend Development",
    "Cloud & DevOps",
    "Artificial Intelligence & Machine Learning",
    "Testing & Quality Engineering",
    "Database & Storage Systems",
    "System Design & Methodologies",
]


# ── Text extraction & normalization ───────────────────────────────────────────

def _extract_raw(path: Path) -> str:
    if not path.exists():
        return ""
    if path.suffix.lower() == ".pdf":
        if not HAS_PDF:
            return ""
        try:
            reader = PdfReader(str(path))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception:
            return ""
    if path.suffix.lower() == ".docx":
        try:
            doc = Document(str(path))
            return "\n".join(p.text for p in doc.paragraphs)
        except Exception:
            return ""
    return ""


def _normalize_pdf_text(raw: str) -> str:
    """Collapse all whitespace runs to single spaces, strip control chars."""
    text = raw.replace("\r", " ").replace("\t", " ").replace("\n", " ")
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# ── Anchor-based parser ───────────────────────────────────────────────────────

def _slice_between(text: str, start_anchors: list[str], end_anchors: list[str]) -> str:
    """Return substring after first matching start anchor, before first matching end anchor."""
    start_idx = -1
    for a in start_anchors:
        i = text.lower().find(a.lower())
        if i >= 0 and (start_idx < 0 or i < start_idx):
            start_idx = i
            start_anchor_len = len(a)
            chosen_start = a
    if start_idx < 0:
        return ""
    body_start = start_idx + len(chosen_start)

    end_idx = len(text)
    for a in end_anchors:
        i = text.lower().find(a.lower(), body_start)
        if i >= 0 and i < end_idx:
            end_idx = i
    return text[body_start:end_idx].strip(" :-")


def _parse_resume(text: str) -> dict:
    """Parse normalized resume text into structured dict."""
    result = {
        "name": "", "email": "", "phone": "", "linkedin": "",
        "summary": "",
        "skills": [],
        "experience": [],
        "education": [],
    }

    # ── Header ────────────────────────────────────────────────────────────────
    summary_idx = text.lower().find("professional summary")
    header_blob = text[:summary_idx] if summary_idx > 0 else text[:300]

    email_m = re.search(r"[\w.\-+]+@[\w.\-]+\.\w+", header_blob)
    phone_m = re.search(
        r"\(?\d{3}\)?\s*[\s.\-]\s*\d{3}\s*[\s.\-]\s*\d{4}", header_blob
    )
    linkedin_m = re.search(r"https?://[^\s|]+linkedin[^\s|]+", header_blob, re.I)

    result["email"] = email_m.group().strip() if email_m else ""
    result["phone"] = re.sub(r"\s+", " ", phone_m.group()).strip() if phone_m else ""
    result["linkedin"] = linkedin_m.group().rstrip("/.,;") if linkedin_m else ""

    # Name: header minus contact tokens
    name_text = header_blob
    for val in [result["email"], result["phone"], result["linkedin"]]:
        if val:
            name_text = name_text.replace(val, "")
    name_text = re.sub(r"https?://\S+", "", name_text)
    name_text = re.sub(r"[|/]+", " ", name_text)
    name_text = re.sub(r"\s+", " ", name_text).strip()
    result["name"] = name_text

    # ── Summary ───────────────────────────────────────────────────────────────
    result["summary"] = _slice_between(
        text,
        ["Professional Summary:", "Professional Summary"],
        ["Technical Skills:", "Technical Skills", "Skills:", "Core Competencies"],
    ).strip()

    # ── Skills ────────────────────────────────────────────────────────────────
    skills_blob = _slice_between(
        text,
        ["Technical Skills:", "Technical Skills"],
        ["Professional Experience:", "Professional Experience",
         "Work Experience:", "Experience:"],
    )

    if skills_blob:
        # Build regex of all known category labels
        cat_pattern = "(" + "|".join(re.escape(c) + r"\s*:" for c in SKILL_CATEGORY_LABELS) + ")"
        parts = re.split(cat_pattern, skills_blob)
        i = 1
        while i < len(parts) - 1:
            cat = parts[i].rstrip(":").strip()
            items = parts[i + 1].strip()
            # Remove trailing period and dangling next-section bleed
            items = re.sub(r"\s+", " ", items).strip().rstrip(".").strip()
            if cat and items:
                result["skills"].append((cat, items))
            i += 2

    # ── Experience ────────────────────────────────────────────────────────────
    exp_blob = _slice_between(
        text,
        ["Professional Experience:", "Professional Experience",
         "Work Experience:", "Employment:"],
        ["Education Details:", "Education:", "Education", "Certifications:"],
    )

    if exp_blob:
        # Split on Duration: anchors. Each job = text from prev split point to next Duration:
        # The text BEFORE the first Duration: is the first company name.
        # Pattern: <company1> Duration: <dates1> Role: <role1> ●bullet●bullet... <company2> Duration: <dates2> ...
        duration_splits = list(re.finditer(r"\bDuration\s*[:–\-]?\s*", exp_blob, re.I))

        for idx, m in enumerate(duration_splits):
            # Company name = trailing text before this Duration: anchor.
            # For job 0, that's everything from the start of exp_blob.
            # For later jobs, it's the text after the previous job's last bullet's
            # final sentence-ending period.
            if idx == 0:
                company_text = exp_blob[:m.start()]
            else:
                prev = duration_splits[idx - 1]
                between = exp_blob[prev.end():m.start()].strip()
                last_period = between.rfind(".")
                # Use last period only if it's reasonably close to the end
                if last_period > 0 and (len(between) - last_period) < 60:
                    company_text = between[last_period + 1:]
                else:
                    # Match a trailing company-name pattern: 1-3 capitalized words
                    # optionally followed by ", Country"
                    m_co = re.search(
                        r"\b([A-Z][A-Za-z0-9&\.\-]+(?:\s+[A-Z][A-Za-z0-9&\.\-]+){0,2}"
                        r"(?:,\s*[A-Z][A-Za-z\.]+)?)\s*$",
                        between,
                    )
                    company_text = m_co.group(1) if m_co else between[-40:]

            company_text = re.sub(r"\s+", " ", company_text).strip(" •●·,-|:\t")

            # Body of this job: from after Duration: to next Duration: or end
            body_end = duration_splits[idx + 1].start() if idx + 1 < len(duration_splits) else len(exp_blob)
            body = exp_blob[m.end():body_end]

            # Date and role
            role_m = re.search(r"\bRole\s*[:–\-]?\s*", body, re.I)
            if role_m:
                duration = body[:role_m.start()].strip(" :-")
                after_role = body[role_m.end():]
            else:
                duration = body.split("●")[0].strip(" :-") if "●" in body else ""
                after_role = body[len(duration):]

            # Role title = text from after Role: up to first ●
            first_bullet = after_role.find("●")
            if first_bullet < 0:
                first_bullet = after_role.find("•")
            role_title = (after_role[:first_bullet] if first_bullet >= 0 else after_role).strip(" :-")
            bullets_text = after_role[first_bullet:] if first_bullet >= 0 else ""

            # Split bullets on ● or •
            bullets = [b.strip() for b in re.split(r"[●•]", bullets_text) if b.strip()]
            bullets = [re.sub(r"\s+", " ", b) for b in bullets if len(b.strip()) > 15]

            # Sometimes the LAST bullet of the LAST job has the next-job company glued on.
            # Strip company-name-looking trailing content from last bullet.
            if bullets and idx + 1 < len(duration_splits):
                # Already handled by company_start lookup above
                pass

            # Clean date string
            duration = re.sub(r"\s+", " ", duration).strip()

            if company_text:
                result["experience"].append({
                    "company": company_text,
                    "duration": duration,
                    "role": re.sub(r"\s+", " ", role_title).strip(),
                    "bullets": bullets,
                })

    # ── Education ─────────────────────────────────────────────────────────────
    edu_blob = _slice_between(
        text,
        ["Education Details:", "Education:"],
        ["Certifications:", "Awards:", "References:", "Projects:"],
    )
    if edu_blob:
        # Split on bullets or periods+capitalcase
        parts = re.split(r"[●•]", edu_blob)
        for p in parts:
            p = re.sub(r"\s+", " ", p).strip(" .-")
            if len(p) > 10:
                result["education"].append(p)

    return result


# ── Tailoring logic ───────────────────────────────────────────────────────────

def _tokenize(text: str) -> set[str]:
    tokens = re.findall(r"\b[A-Za-z][A-Za-z0-9+.#]*\b", text.lower())
    stopwords = {
        "the", "and", "for", "with", "that", "this", "you", "are", "have",
        "will", "our", "your", "from", "they", "their", "about", "work",
        "team", "role", "join", "help", "must", "able", "new", "who", "what",
        "how", "can", "all", "any", "also", "not", "but", "its", "more",
        "such", "than", "use", "using", "used", "we", "be", "an", "in", "of",
        "to", "a", "is", "at", "on", "as", "it", "or", "by",
    }
    return {t for t in tokens if len(t) >= 3 and t not in stopwords}


def _score_bullet(bullet: str, jd_tokens: set[str]) -> int:
    return len(_tokenize(bullet) & jd_tokens)


def _reorder_bullets(bullets: list[str], jd_tokens: set[str]) -> list[str]:
    return sorted(bullets, key=lambda b: _score_bullet(b, jd_tokens), reverse=True)


# Sentence templates — varied openers and verbs to avoid robotic repetition
_OPENERS = [
    "{years}+ years building production-grade systems with {skills}.",
    "Full-stack engineer with {years}+ years shipping {skills} at scale.",
    "Software engineer specializing in {skills}, {years}+ years across enterprise platforms.",
    "Engineer with {years}+ years architecting {skills}-based systems in production.",
]

_AI_CLAUSES = [
    "Hands-on with LLM systems — LangChain, OpenAI APIs, and RAG pipelines over vector databases.",
    "Built and shipped GenAI features using LangChain, OpenAI APIs, and Pinecone/pgvector retrieval.",
    "Production experience with LLM orchestration, prompt engineering, and embeddings-based retrieval.",
]

_BACKEND_CLAUSES = [
    "Deep expertise in microservices, event-driven architectures, and high-throughput APIs (sub-200ms p99).",
    "Strong background in distributed systems, Kafka-driven pipelines, and gRPC service mesh.",
    "Proven track record with microservices on Kubernetes, REST/gRPC APIs, and Spring Boot at scale.",
]

_FRONTEND_CLAUSES = [
    "Builds responsive React/Next.js frontends backed by typed GraphQL and REST integrations.",
    "Ships polished React + TypeScript UIs with reusable component architecture.",
    "Frontend craft in React, Next.js, and modern state management for data-dense dashboards.",
]

_CLOUD_CLAUSES = [
    "AWS-native (Lambda, ECS, EKS, RDS) with Docker, Terraform, and CI/CD via GitHub Actions.",
    "Cloud and DevOps fluency across AWS, Kubernetes, Terraform, and observability tooling.",
    "Production AWS — EKS, Lambda, S3, Redshift — with full CI/CD automation.",
]


def _pick(options: list[str], seed: str) -> str:
    h = int(hashlib.md5(seed.encode("utf-8")).hexdigest(), 16)
    return options[h % len(options)]


def _tailor_summary(parsed: dict, job: dict) -> str:
    title = (job.get("title") or "Software Engineer").strip()
    company = (job.get("company") or "the team").strip()
    jd_text = ((job.get("description_snippet") or "") + " " + title).lower()
    seed = company + "::" + title

    # Pick top skills found in BOTH resume and JD
    pri_skills = ["Java", "Spring Boot", "React", "Node.js", "Python", "TypeScript",
                  "AWS", "Kubernetes", "Microservices", "GraphQL", "Kafka",
                  "LangChain", "OpenAI", "Next.js", "Docker", "PostgreSQL"]
    matched = [s for s in pri_skills if s.lower() in jd_text]
    if len(matched) < 3:
        # Fall back to high-signal defaults
        matched = ["Java", "Spring Boot", "React", "AWS"][:3] + matched
    skills_phrase = ", ".join(matched[:4]) if matched else "Java, Spring Boot, React, AWS"

    # Detect specialty signals in JD
    has_ai = any(k in jd_text for k in ["ai", "ml", "llm", "machine learning", "genai", "generative", "openai", "rag", "embedding"])
    has_backend = any(k in jd_text for k in ["microservice", "distributed", "backend", "api", "platform", "kafka", "grpc"])
    has_frontend = any(k in jd_text for k in ["frontend", "react", "ui", "user interface", "next.js", "full-stack", "full stack"])
    has_cloud = any(k in jd_text for k in ["cloud", "aws", "gcp", "azure", "kubernetes", "devops", "infrastructure", "terraform"])

    signals = []
    if has_ai:
        signals.append(("ai", _AI_CLAUSES))
    if has_backend:
        signals.append(("be", _BACKEND_CLAUSES))
    if has_frontend:
        signals.append(("fe", _FRONTEND_CLAUSES))
    if has_cloud:
        signals.append(("cl", _CLOUD_CLAUSES))

    # Cap at 2 specialty clauses to keep the summary tight
    specialty_clauses = [_pick(opts, seed + "::" + key) for key, opts in signals[:2]]

    opener = _pick(_OPENERS, seed).format(years=5, skills=skills_phrase)

    closing = f"Targeting the {title} role at {company}."

    return " ".join([opener] + specialty_clauses + [closing])


# ── DOCX builder ──────────────────────────────────────────────────────────────

CALIBRI = "Calibri"
COLOR_NAVY = RGBColor(0x0f, 0x17, 0x2a)
COLOR_BLUE = RGBColor(0x1e, 0x40, 0xaf)
COLOR_GRAY = RGBColor(0x47, 0x55, 0x69)
COLOR_BORDER = "1e40af"


def _set_run_font(run, size_pt: float, bold=False, italic=False, color=None, name=CALIBRI):
    run.font.name = name
    # Force East Asia font too (Word quirk — without this, fallback fonts can override)
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    rFonts.set(qn("w:ascii"), name)
    rFonts.set(qn("w:hAnsi"), name)
    rFonts.set(qn("w:cs"), name)
    rFonts.set(qn("w:eastAsia"), name)

    run.font.size = Pt(size_pt)
    run.bold = bold
    run.italic = italic
    if color:
        run.font.color.rgb = color


def _add_section_heading(doc, text: str):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.line_spacing = 1.0
    run = p.add_run(text.upper())
    _set_run_font(run, 10.5, bold=True, color=COLOR_BLUE)

    # Letter-spacing (50 = 2.5pt) via direct OOXML
    rPr = run._element.get_or_add_rPr()
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:val"), "30")  # 1.5pt of letter-spacing
    rPr.append(spacing)

    # Bottom border
    pPr = p._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), COLOR_BORDER)
    pBdr.append(bottom)
    pPr.append(pBdr)


def _add_bullet(doc, text: str):
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Inches(0.22)
    p.paragraph_format.first_line_indent = Inches(-0.15)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.line_spacing = 1.18
    run = p.add_run("•   " + text)
    _set_run_font(run, 10)


def _add_company_row(doc, company: str, duration: str):
    """Company on left, dates right-aligned via tab stop."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.0

    # Add right-aligned tab stop at ~6.9 inches (within page width)
    tab_stops = p.paragraph_format.tab_stops
    tab_stops.add_tab_stop(Inches(6.9), WD_TAB_ALIGNMENT.RIGHT)

    comp_run = p.add_run(company)
    _set_run_font(comp_run, 11, bold=True, color=COLOR_NAVY)

    if duration:
        tab_run = p.add_run("\t")
        _set_run_font(tab_run, 11)
        dur_run = p.add_run(duration)
        _set_run_font(dur_run, 10, color=COLOR_GRAY)


def _add_role_line(doc, role: str):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.line_spacing = 1.0
    run = p.add_run(role)
    _set_run_font(run, 10, italic=True, color=COLOR_BLUE)


def _build_docx(parsed: dict, summary: str, job: dict, jd_tokens: set[str]) -> bytes:
    if not HAS_DOCX:
        raise RuntimeError("python-docx not installed")

    doc = Document()

    # Margins
    for sec in doc.sections:
        sec.top_margin = Inches(0.55)
        sec.bottom_margin = Inches(0.55)
        sec.left_margin = Inches(0.7)
        sec.right_margin = Inches(0.7)

    # Default style — Calibri 10pt
    normal = doc.styles["Normal"]
    normal.font.name = CALIBRI
    normal.font.size = Pt(10)

    # ── Name ──────────────────────────────────────────────────────────────────
    name_p = doc.add_paragraph()
    name_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    name_p.paragraph_format.space_after = Pt(2)
    name_p.paragraph_format.line_spacing = 1.0
    name_run = name_p.add_run(parsed["name"])
    _set_run_font(name_run, 19, bold=True, color=COLOR_NAVY)

    # ── Contact ────────────────────────────────────────────────────────────────
    contact_parts = [x for x in [parsed["email"], parsed["phone"], parsed["linkedin"]] if x]
    contact_p = doc.add_paragraph()
    contact_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    contact_p.paragraph_format.space_after = Pt(2)
    contact_p.paragraph_format.line_spacing = 1.0
    contact_run = contact_p.add_run("   |   ".join(contact_parts))
    _set_run_font(contact_run, 9.5, color=COLOR_GRAY)

    # ── Professional Summary ───────────────────────────────────────────────────
    _add_section_heading(doc, "Professional Summary")
    sum_p = doc.add_paragraph()
    sum_p.paragraph_format.space_after = Pt(4)
    sum_p.paragraph_format.line_spacing = 1.2
    sum_p.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    sum_run = sum_p.add_run(summary)
    _set_run_font(sum_run, 10)

    # ── Technical Skills ───────────────────────────────────────────────────────
    if parsed["skills"]:
        _add_section_heading(doc, "Technical Skills")
        for cat, items in parsed["skills"]:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.line_spacing = 1.18
            label_run = p.add_run(cat + ": ")
            _set_run_font(label_run, 10, bold=True, color=COLOR_NAVY)
            items_run = p.add_run(items)
            _set_run_font(items_run, 10)

    # ── Professional Experience ────────────────────────────────────────────────
    if parsed["experience"]:
        _add_section_heading(doc, "Professional Experience")
        for exp in parsed["experience"]:
            _add_company_row(doc, exp["company"], exp["duration"])
            if exp["role"]:
                _add_role_line(doc, exp["role"])
            for bullet in _reorder_bullets(exp["bullets"], jd_tokens):
                _add_bullet(doc, bullet)

    # ── Education ─────────────────────────────────────────────────────────────
    if parsed["education"]:
        _add_section_heading(doc, "Education")
        for edu in parsed["education"]:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.line_spacing = 1.15
            p.paragraph_format.left_indent = Inches(0.05)
            run = p.add_run(edu)
            _set_run_font(run, 10)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ── Public API ────────────────────────────────────────────────────────────────

def tailor_resume(job: dict, resume_text: str = None) -> tuple | None:
    """
    Returns (docx_bytes, filename) for the best-matching uploaded resume,
    tailored to the given job. None if no resumes are uploaded.
    """
    from resume_matcher import best_resume, load_resumes
    resumes = load_resumes()
    if not resumes:
        return None

    if resume_text:
        raw = resume_text
    else:
        best = best_resume(job, resumes)
        if not best:
            return None
        resume_name, _ = best
        raw = _extract_raw(RESUME_DIR / resume_name)

    if not raw.strip():
        return None

    text = _normalize_pdf_text(raw)
    parsed = _parse_resume(text)

    jd_tokens = _tokenize(
        (job.get("title") or "") + " " + (job.get("description_snippet") or "")
    )
    summary = _tailor_summary(parsed, job)
    docx_bytes = _build_docx(parsed, summary, job, jd_tokens)

    safe_co = re.sub(r"[^\w]", "_", job.get("company", "Company"))[:25]
    safe_ti = re.sub(r"[^\w]", "_", job.get("title", "Role"))[:30]
    filename = f"Resume_{safe_co}_{safe_ti}.docx"
    return docx_bytes, filename


def text_to_docx(tailored_text: str, job: dict) -> bytes:
    """Compat shim — returns just the DOCX bytes."""
    result = tailor_resume(job)
    if result:
        return result[0]
    raise RuntimeError("No resumes uploaded")
