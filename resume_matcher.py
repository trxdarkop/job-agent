import hashlib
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

# Optional semantic-matching path. Loaded lazily so the (~80MB) model + torch
# import don't slow the cold start of every CLI command.
_SEMANTIC_AVAILABLE: bool | None = None
_SEMANTIC_MODEL = None
_EMBEDDING_CACHE: dict[str, list[float]] = {}


def _semantic_ready() -> bool:
    global _SEMANTIC_AVAILABLE, _SEMANTIC_MODEL
    if _SEMANTIC_AVAILABLE is not None:
        return _SEMANTIC_AVAILABLE
    try:
        from sentence_transformers import SentenceTransformer  # noqa
        _SEMANTIC_AVAILABLE = True
    except Exception:
        _SEMANTIC_AVAILABLE = False
    return _SEMANTIC_AVAILABLE


def _get_model():
    """Lazy-load the sentence-transformer model. Cached after first call."""
    global _SEMANTIC_MODEL
    if _SEMANTIC_MODEL is None:
        from sentence_transformers import SentenceTransformer
        # all-MiniLM-L6-v2: ~80MB, 384-dim embeddings, CPU-friendly, accurate for short text.
        _SEMANTIC_MODEL = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    return _SEMANTIC_MODEL


def _embed(text: str) -> list[float] | None:
    """Compute a unit-norm embedding for `text`. Cached by hash. Returns None on failure."""
    if not text or not _semantic_ready():
        return None
    key = hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()
    if key in _EMBEDDING_CACHE:
        return _EMBEDDING_CACHE[key]
    try:
        vec = _get_model().encode([text], normalize_embeddings=True)[0].tolist()
    except Exception:
        return None
    _EMBEDDING_CACHE[key] = vec
    return vec


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    # Vectors come pre-normalized → dot product equals cosine similarity.
    return float(sum(x * y for x, y in zip(a, b)))


def _semantic_score(job_text: str, resume_text: str) -> float:
    """Semantic similarity in [0, 1]. Returns 0.0 if embedding unavailable."""
    a = _embed(job_text)
    if a is None:
        return 0.0
    # Resume can be long — clip so embeddings stay focused, but keep enough to
    # cover the skills/experience sections (often past the 2000-char mark on a
    # 2-page resume), which were getting truncated before.
    b = _embed(resume_text[:4000])
    if b is None:
        return 0.0
    # Cosine sim is in [-1, 1]; clamp + rescale to [0, 1].
    sim = _cosine(a, b)
    return max(0.0, min(1.0, (sim + 1.0) / 2.0))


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


# ─── Boundary-aware matching ───
# Naive str.replace / `in` checks corrupt tokens (e.g. "go"→"golang" mangles
# "google", "ml"→"machine learning" mangles "html") and create false-positive
# skill hits ("java" inside "javascript", "rust" inside "trust"). We match each
# term only when it isn't flanked by another alphanumeric char. Special chars in
# terms (c++, c#, node.js, ci/cd) are escaped, so the boundaries still hold.

def _boundary_re(term: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])")

# Longest-first so multi-word aliases ("google cloud") win over their prefixes ("go").
_ALIAS_PATTERNS = [
    (_boundary_re(alias), canonical)
    for alias, canonical in sorted(SKILL_ALIASES.items(), key=lambda kv: -len(kv[0]))
]
_SKILL_PATTERNS = [(skill, _boundary_re(skill)) for skill in TECH_SKILLS]


def _normalize_aliases(text: str) -> str:
    for pat, canonical in _ALIAS_PATTERNS:
        text = pat.sub(canonical, text)
    return text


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
    text = _normalize_aliases(text.lower())
    tokens = re.findall(r"\b[\w.+#/-]+\b", text)
    return [t for t in tokens if len(t) >= 2]


def _extract_skills(text: str) -> set[str]:
    """Extract recognized tech skills from text."""
    text_lower = _normalize_aliases(text.lower())
    found = set()
    for skill, pat in _SKILL_PATTERNS:
        if pat.search(text_lower):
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

        # Signal 5 (optional): Semantic similarity via embeddings. When the
        # sentence-transformers model is available, it replaces the bigram
        # signal and absorbs part of the TF-IDF weight — embeddings capture
        # paraphrases and concept overlap that token matching misses.
        semantic = _semantic_score(job_text, resume_text) if _semantic_ready() else 0.0

        if semantic > 0:
            composite = (
                (tfidf    * 0.15) +
                (semantic * 0.25) +
                (skill_score * 0.25) +
                (intent   * 0.35)
            )
        else:
            composite = (
                (tfidf       * 0.25) +
                (bigram_score* 0.10) +
                (skill_score * 0.25) +
                (intent      * 0.40)
            )

        details = {
            "tfidf": round(tfidf, 3),
            "bigram": round(bigram_score, 3),
            "skill_match": round(skill_score, 3),
            "intent": round(intent, 3),
            "semantic": round(semantic, 3) if semantic else None,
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
