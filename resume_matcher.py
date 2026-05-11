import math
import re
from collections import Counter
from pathlib import Path

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    from docx import Document
except ImportError:
    Document = None

RESUME_DIR = Path(__file__).parent / "resumes"

# ─── Tech skill glossary for better matching ───
TECH_SKILLS = {
    # Languages
    "python", "java", "javascript", "typescript", "golang", "ruby", "rust",
    "kotlin", "swift", "scala", "perl", "php", "csharp", "cplusplus",
    # Frameworks / Libraries
    "react", "angular", "vue", "nextjs", "django", "flask", "fastapi",
    "spring", "springboot", "nodejs", "express", "rails", "laravel",
    "tensorflow", "pytorch", "keras", "scikit", "pandas", "numpy",
    # Cloud / Infra
    "aws", "gcp", "azure", "docker", "kubernetes", "terraform", "ansible",
    "jenkins", "circleci", "github", "gitlab", "kafka", "rabbitmq",
    "redis", "elasticsearch", "nginx", "prometheus", "grafana",
    # Databases
    "postgresql", "postgres", "mysql", "mongodb", "dynamodb", "cassandra",
    "sqlite", "oracle", "mssql", "cockroachdb", "snowflake", "bigquery",
    "redshift", "databricks", "supabase", "firebase",
    # Concepts
    "microservices", "graphql", "grpc", "restful", "cicd", "devops",
    "agile", "scrum", "kanban", "tdd", "bdd", "oauth", "saml", "sso",
    "machine learning", "deep learning", "nlp", "computer vision",
    "data engineering", "data pipeline", "etl", "streaming",
}

# Aliases: map common variations to canonical forms
SKILL_ALIASES = {
    "js": "javascript", "ts": "typescript", "go": "golang",
    "c++": "cplusplus", "c#": "csharp", "node": "nodejs",
    "node.js": "nodejs", "next.js": "nextjs", "react.js": "react",
    "vue.js": "vue", "angular.js": "angular", "express.js": "express",
    "spring boot": "springboot", "sci-kit": "scikit", "sklearn": "scikit",
    "scikit-learn": "scikit", "fast api": "fastapi",
    "postgres": "postgresql", "pg": "postgresql",
    "k8s": "kubernetes", "tf": "terraform",
    "ci/cd": "cicd", "ci cd": "cicd",
    "rest": "restful", "rest api": "restful", "restapi": "restful",
    "ml": "machine learning", "dl": "deep learning",
    "gcloud": "gcp", "google cloud": "gcp",
    "amazon web services": "aws", "microsoft azure": "azure",
}


def _ensure_dir():
    RESUME_DIR.mkdir(exist_ok=True)


def save_resume(uploaded_file) -> str:
    """Save a Streamlit uploaded file to resumes/ folder. Returns filename."""
    _ensure_dir()
    path = RESUME_DIR / uploaded_file.name
    path.write_bytes(uploaded_file.getbuffer())
    return uploaded_file.name


def extract_text(path: Path) -> str:
    """Extract plain text from PDF or DOCX file."""
    if not path.exists():
        return ""

    if path.suffix.lower() == ".pdf":
        if PdfReader is None:
            return ""
        try:
            reader = PdfReader(str(path))
            text = "".join(page.extract_text() or "" for page in reader.pages)
            return text
        except Exception:
            return ""

    if path.suffix.lower() == ".docx":
        if Document is None:
            return ""
        try:
            doc = Document(str(path))
            text = "\n".join(p.text for p in doc.paragraphs)
            return text
        except Exception:
            return ""

    return ""


def load_resumes() -> dict[str, str]:
    """Returns {filename: extracted_text} for all resumes in resumes/ folder."""
    _ensure_dir()
    resumes = {}
    for path in RESUME_DIR.glob("*"):
        if path.is_file() and path.suffix.lower() in (".pdf", ".docx"):
            text = extract_text(path)
            if text.strip():
                resumes[path.name] = text
    return resumes


def _tokenize(text: str) -> list[str]:
    """Extract meaningful tokens from text."""
    text = text.lower()
    # Normalize aliases first
    for alias, canonical in SKILL_ALIASES.items():
        text = text.replace(alias, canonical)
    tokens = re.findall(r"\b[\w.+#/-]+\b", text)
    return [t for t in tokens if len(t) >= 2]


def _extract_skills(text: str) -> set[str]:
    """Extract recognized tech skills from text."""
    text_lower = text.lower()
    # Normalize aliases
    for alias, canonical in SKILL_ALIASES.items():
        text_lower = text_lower.replace(alias, canonical)
    found = set()
    for skill in TECH_SKILLS:
        if skill in text_lower:
            found.add(skill)
    return found


def _bigrams(tokens: list[str]) -> list[str]:
    """Generate bigrams from token list."""
    return [f"{tokens[i]} {tokens[i+1]}" for i in range(len(tokens) - 1)]


# Intent tags grouped so we know which are mutually-exclusive (so we can penalize
# mismatches like JD=backend / Resume=frontend).
_INTENT_GROUPS = {
    "backend":  ["backend", "back-end", "back end", "server-side", "server side"],
    "frontend": ["frontend", "front-end", "front end", "ui engineer", "ui developer", "web ui"],
    "fullstack": ["full stack", "full-stack", "fullstack"],
    "ai":       ["ai engineer", "ai developer", "ai full stack", "ai backend",
                 "ai-powered", "ai powered", "ml engineer", "machine learning",
                 "deep learning", "llm", "genai", "generative ai", "nlp",
                 "computer vision", "rag", "langchain", "openai"],
    "data":     ["data engineer", "data engineering", "data platform", "data pipeline", "etl"],
    "devops":   ["devops", "site reliability", "sre", "platform engineer", "infrastructure engineer"],
    "mobile":   ["ios developer", "android developer", "mobile engineer", "react native"],
    "senior":   ["senior", "staff", "principal", "lead", "architect"],
    "junior":   ["junior", "intern", "entry level", "entry-level", "new grad", "new-grad", "graduate"],
}

# Mutually-exclusive intent pairs — JD has one and resume has the other → strong penalty.
_INTENT_CONFLICTS = [
    ("backend", "frontend"),
    ("ai", "frontend"),
    ("senior", "junior"),
]


def _detect_intents(text: str) -> set[str]:
    """Return the set of intent tags found in the text."""
    text = " " + text.lower() + " "
    intents = set()
    for tag, phrases in _INTENT_GROUPS.items():
        for phrase in phrases:
            # Match as a whole-word phrase
            if " " + phrase + " " in text or " " + phrase + "." in text or " " + phrase + "," in text:
                intents.add(tag)
                break
    return intents


def _intent_score(job_intents: set[str], resume_intents: set[str]) -> float:
    """
    Returns a score in [0, 1] reflecting how well the resume's role intent
    matches the JD's role intent. Penalizes mutual-exclusion conflicts.
    """
    if not job_intents:
        return 0.5  # neutral if JD has no clear intent signal

    overlap = job_intents & resume_intents

    # Conflict penalty: JD has X, resume has the opposite intent
    conflicts = 0
    for a, b in _INTENT_CONFLICTS:
        if (a in job_intents and b in resume_intents and a not in resume_intents) or \
           (b in job_intents and a in resume_intents and b not in resume_intents):
            conflicts += 1

    base = len(overlap) / len(job_intents) if job_intents else 0.5
    # Each conflict drops the score by 0.4 (clamped >= 0)
    return max(0.0, base - 0.4 * conflicts)


def _tfidf_score(job_tokens: list[str], resume_tokens: list[str]) -> float:
    """
    Compute a TF-IDF inspired relevance score.
    Measures how well the resume covers the job's important terms.
    """
    if not job_tokens or not resume_tokens:
        return 0.0

    # Term frequency in job description
    job_tf = Counter(job_tokens)
    resume_token_set = set(resume_tokens)

    # Weight rarer job terms higher (inverse frequency proxy)
    total_job_terms = len(job_tokens)
    unique_job_terms = len(job_tf)

    if unique_job_terms == 0:
        return 0.0

    score = 0.0
    max_possible = 0.0

    for term, count in job_tf.items():
        # IDF-like weight: rarer terms in the job desc are more important
        weight = 1.0 + math.log(total_job_terms / (count + 1))
        max_possible += weight

        if term in resume_token_set:
            score += weight

    return score / max_possible if max_possible > 0 else 0.0


def match_resumes(job: dict, resumes: dict[str, str]) -> list[tuple[str, float, dict]]:
    """
    Score each resume against the job using multi-signal matching.
    Returns [(resume_name, score, details), ...] sorted descending by score.
    Score is 0.0 to 1.0. Details contains skill_match, tfidf, missing_skills.
    """
    if not resumes:
        return []

    job_text = (
        ((job.get("title") or "") + " ") * 3  # Title weighted 3x
        + (job.get("description_snippet") or "")
    )
    job_tokens = _tokenize(job_text)
    job_bigrams = _bigrams(job_tokens)
    job_skills = _extract_skills(job_text)
    job_intents = _detect_intents(job_text)

    if not job_tokens:
        return [(name, 0.5, {}) for name in resumes]

    results = []
    for resume_name, resume_text in resumes.items():
        resume_tokens = _tokenize(resume_text)
        resume_bigrams = set(_bigrams(resume_tokens))
        resume_skills = _extract_skills(resume_text)

        # Resume intent comes from filename + first 400 chars of body (where the
        # headline / professional summary opener lives — e.g. "Backend Developer
        # with 5 years..." or "Frontend-focused Full Stack Engineer...").
        resume_intent_text = resume_name + " " + resume_text[:400]
        resume_intents = _detect_intents(resume_intent_text)

        # Signal 1: TF-IDF token overlap (25% weight)
        tfidf = _tfidf_score(job_tokens, resume_tokens)

        # Signal 2: Bigram overlap — multi-word phrases (10% weight)
        if job_bigrams:
            bigram_matches = sum(1 for bg in job_bigrams if bg in resume_bigrams)
            bigram_score = bigram_matches / len(job_bigrams)
        else:
            bigram_score = 0.0

        # Signal 3: Tech skill overlap (25% weight)
        if job_skills:
            matched_skills = job_skills & resume_skills
            skill_score = len(matched_skills) / len(job_skills)
            missing_skills = job_skills - resume_skills
        else:
            matched_skills = set()
            skill_score = 0.5
            missing_skills = set()

        # Signal 4: Role-intent match (40% weight — DECIDING FACTOR when resumes
        # have nearly-identical skills sections, like backend vs frontend variants)
        intent = _intent_score(job_intents, resume_intents)

        composite = (tfidf * 0.25) + (bigram_score * 0.10) + (skill_score * 0.25) + (intent * 0.40)

        details = {
            "tfidf": round(tfidf, 3),
            "bigram": round(bigram_score, 3),
            "skill_match": round(skill_score, 3),
            "intent": round(intent, 3),
            "matched_intents": sorted(job_intents & resume_intents),
            "job_intents": sorted(job_intents),
            "resume_intents": sorted(resume_intents),
            "matched_skills": sorted(matched_skills),
            "missing_skills": sorted(missing_skills),
        }

        results.append((resume_name, composite, details))

    return sorted(results, key=lambda x: x[1], reverse=True)


def best_resume(job: dict, resumes: dict[str, str]) -> tuple[str, float] | None:
    """Returns (filename, score) of best-matching resume, or None if no resumes."""
    matches = match_resumes(job, resumes)
    if matches:
        name, score, _details = matches[0]
        return (name, score)
    return None


def get_skill_gaps(job: dict, resumes: dict[str, str]) -> dict[str, list[str]]:
    """Returns {resume_name: [missing_skills]} for all resumes."""
    matches = match_resumes(job, resumes)
    return {name: details.get("missing_skills", []) for name, _score, details in matches}


def delete_resume(filename: str):
    """Delete a resume file."""
    path = RESUME_DIR / filename
    if path.exists():
        path.unlink()
