import hashlib
import math
import re
from collections import Counter
from pathlib import Path

# Bump when match_resumes' math changes — it is part of the persisted cache key,
# so bumping it makes every stale cached score miss instead of being served.
SCORER_VERSION = "v2"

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
#
# USE_SEMANTIC: None = auto (on iff sentence-transformers is importable),
# True/False = force. build_feed.py sets it from feed_config.toml; the
# dashboard leaves it on auto, so small hosts without torch stay keyword-only.
USE_SEMANTIC: bool | None = None
_SEMANTIC_IMPORTABLE: bool | None = None
_SEMANTIC_MODEL = None
_EMBEDDING_CACHE: dict[str, list[float]] = {}


def _semantic_ready() -> bool:
    global _SEMANTIC_IMPORTABLE
    if USE_SEMANTIC is False:
        return False
    if _SEMANTIC_IMPORTABLE is None:
        try:
            import sentence_transformers  # noqa: F401
            _SEMANTIC_IMPORTABLE = True
        except Exception:
            _SEMANTIC_IMPORTABLE = False
    return _SEMANTIC_IMPORTABLE


def _get_model():
    """Lazy-load the sentence-transformer model. Cached after first call."""
    global _SEMANTIC_MODEL
    if _SEMANTIC_MODEL is None:
        from sentence_transformers import SentenceTransformer
        # all-MiniLM-L6-v2: ~80MB, 384-dim embeddings, CPU-friendly, accurate for short text.
        _SEMANTIC_MODEL = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    return _SEMANTIC_MODEL


def _emb_key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def embed_many(texts: list[str]) -> None:
    """Embed every not-yet-cached text in one batched encode (much faster than one at a time)."""
    if not _semantic_ready():
        return
    todo: dict[str, str] = {}
    for t in texts:
        if t:
            k = _emb_key(t)
            if k not in _EMBEDDING_CACHE:
                todo.setdefault(k, t)
    if not todo:
        return
    vecs = _get_model().encode(list(todo.values()), normalize_embeddings=True, batch_size=64)
    for k, v in zip(todo, vecs):
        _EMBEDDING_CACHE[k] = v.tolist()


def _embed(text: str) -> list[float] | None:
    """Compute a unit-norm embedding for `text`. Cached by hash. Returns None on failure."""
    if not text or not _semantic_ready():
        return None
    key = _emb_key(text)
    if key not in _EMBEDDING_CACHE:
        try:
            embed_many([text])
        except Exception:
            return None
    return _EMBEDDING_CACHE.get(key)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    # Vectors come pre-normalized → dot product equals cosine similarity.
    return float(sum(x * y for x, y in zip(a, b)))


def _resume_chunks(text: str, size: int = 800, overlap: int = 150) -> list[str]:
    # all-MiniLM-L6-v2 truncates input at 256 tokens (~1,000 chars), so one
    # embedding of a 2-page resume only ever "saw" its header. Embed overlapping
    # chunks instead and take the best-matching one per job.
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    return [text[i:i + size] for i in range(0, len(text), size - overlap)][:16]


def semantic_job_text(job: dict) -> str:
    # The full description (feed only) says far more than the 300-char snippet;
    # capped near the model's input limit.
    body = job.get("description_full") or job.get("description_snippet") or ""
    return f"{job.get('title') or ''}. {body}"[:1200]


def _semantic_score(job_vec: list[float] | None, resume_vecs: list[list[float]]) -> float:
    """Best chunk cosine, rescaled from [-1, 1] to [0, 1]. 0.0 if embeddings unavailable."""
    if not job_vec or not resume_vecs:
        return 0.0
    sim = max(_cosine(job_vec, rv) for rv in resume_vecs)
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

# ─── Language / specialisation fit ───
#
# Which broad track is this job (or resume) about? Resolved by counting DISTINCT
# keyword hits and taking the winner — NOT by if/elif order, which used to make a
# frontend job that mentioned AI once prefer the AI resume.
#
# Every keyword goes through _boundary_re. The old predicates used raw substring
# tests, so `"ai "` matched openai/devai/Chennai/Mumbai (84% of its hits) and
# `" java "` missed "Java\nDeveloper" and "Java/Spring".

LANG_KEYWORDS = {
    "ai_python": ["python", "django", "flask", "fastapi", "ai", "llm", "genai",
                  "langchain", "machine learning", "pytorch", "tensorflow", "rag",
                  "nlp", "data science"],
    "java":      ["java", "spring boot", "spring framework", "spring", "jvm",
                  "hibernate", "maven", "kotlin"],
    "frontend":  ["frontend", "front-end", "front end", "react", "angular", "vue",
                  "typescript", "css", "next.js", "ui engineer"],
}

_LANG_PATTERNS = {
    lang: [(kw, _boundary_re(kw)) for kw in kws] for lang, kws in LANG_KEYWORDS.items()
}

# job language → resume language → fit in [0,1]. 1.0 on the diagonal; the
# "generic" row keeps a standing preference for the AI/Python resume without
# letting it saturate the score.
_LANG_FIT = {
    ("ai_python", "ai_python"): 1.00, ("ai_python", "java"): 0.30,
    ("ai_python", "frontend"): 0.20,  ("ai_python", "generic"): 0.55,
    ("java", "ai_python"): 0.30,      ("java", "java"): 1.00,
    ("java", "frontend"): 0.25,       ("java", "generic"): 0.55,
    ("frontend", "ai_python"): 0.25,  ("frontend", "java"): 0.25,
    ("frontend", "frontend"): 1.00,   ("frontend", "generic"): 0.55,
    ("generic", "ai_python"): 0.70,   ("generic", "java"): 0.60,
    ("generic", "frontend"): 0.55,    ("generic", "generic"): 0.65,
}


def _detect_lang(text: str) -> str:
    """Dominant track for a job description or a resume filename."""
    low = re.sub(r"\s+", " ", (text or "").lower())
    if not low.strip():
        return "generic"
    scores = {
        lang: sum(1 for _kw, rx in pats if rx.search(low))
        for lang, pats in _LANG_PATTERNS.items()
    }
    best = max(scores, key=lambda k: scores[k])
    if scores[best] == 0:
        return "generic"
    # A tie is not a signal — fall back to generic rather than picking by dict order.
    if list(scores.values()).count(scores[best]) > 1:
        return "generic"
    return best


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
    return _tfidf_score_set(job_tokens, set(resume_tokens))


def _tfidf_score_set(job_tokens: list[str], resume_token_set: set[str]) -> float:
    if not job_tokens or not resume_token_set:
        return 0.0

    # Term frequency in job description
    job_tf = Counter(job_tokens)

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


# Resume-side features never change between jobs, but match_resumes used to
# recompute them for every resume on every job — resumes are pages long while
# job snippets are ~300 chars, so that repeated work was most of the scoring
# time. Keyed on the text's hash so an edited resume never serves stale features.
_RESUME_FEATURE_CACHE: dict[tuple[str, str], dict] = {}


def _resume_features(resume_name: str, resume_text: str) -> dict:
    key = (resume_name, hashlib.sha1(resume_text.encode("utf-8", "ignore")).hexdigest())
    feats = _RESUME_FEATURE_CACHE.get(key)
    if feats is None:
        tokens = _tokenize(resume_text)
        feats = {
            "token_set": set(tokens),
            "bigrams": set(_bigrams(tokens)),
            "skills": _extract_skills(resume_text),
            # Filename + first 400 chars of body, where the headline / summary
            # opener lives ("Backend Developer with 5 years...").
            "intents": _detect_intents(resume_name + " " + resume_text[:400]),
            "lang": _detect_lang(resume_name),
        }
        _RESUME_FEATURE_CACHE[key] = feats
    return feats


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

    job_lang = _detect_lang(job_text)

    if not job_tokens:
        return [(name, 0.5, {}) for name in resumes]

    use_semantic = _semantic_ready()
    job_vec = _embed(semantic_job_text(job)) if use_semantic else None

    results = []
    for resume_name, resume_text in resumes.items():
        feats = _resume_features(resume_name, resume_text)
        resume_bigrams = feats["bigrams"]
        resume_skills = feats["skills"]
        resume_intents = feats["intents"]

        # Signal 1: TF-IDF token overlap (25% weight)
        tfidf = _tfidf_score_set(job_tokens, feats["token_set"])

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
        semantic = 0.0
        if job_vec is not None:
            chunks = _resume_chunks(resume_text)
            embed_many(chunks)
            semantic = _semantic_score(job_vec, [v for v in (_EMBEDDING_CACHE.get(_emb_key(c)) for c in chunks) if v])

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

        # Language fit as a WEIGHTED SIGNAL, not an additive bonus.
        #
        # The old code added up to +0.50 then clipped at 1.0. Pre-bonus scores
        # average ~0.48, so the bonus saturated most jobs: 58 of 500 landed at
        # exactly 1.00 and two-thirds above 0.70, which destroyed the ranking the
        # score exists to provide. A convex blend of two [0,1] values stays in
        # [0,1] by construction — no clipping, no ties from clipping.
        resume_lang = feats["lang"]
        lang_fit = _LANG_FIT.get((job_lang, resume_lang), 0.5)
        composite = 0.80 * composite + 0.20 * lang_fit

        details = {
            "tfidf": round(tfidf, 3),
            "bigram": round(bigram_score, 3),
            "skill_match": round(skill_score, 3),
            "intent": round(intent, 3),
            "semantic": round(semantic, 3) if semantic else None,
            "lang_fit": round(lang_fit, 3),
            "job_lang": job_lang,
            "resume_lang": resume_lang,
            "matched_intents": sorted(job_intents & resume_intents),
            "job_intents": sorted(job_intents),
            "resume_intents": sorted(resume_intents),
            "matched_skills": sorted(matched_skills),
            "missing_skills": sorted(missing_skills),
        }

        results.append((resume_name, composite, details))

    return sorted(results, key=lambda x: x[1], reverse=True)


def scorer_cache_key(resumes: dict[str, str]) -> str:
    """
    Cache key for persisted match scores.

    Two things were wrong with the old `"|".join(sorted(resumes))`: it was built
    independently at two call sites (which could drift), and it keyed on
    FILENAMES only — so editing a resume's contents silently reused stale scores,
    and a change to the scoring math left the DB serving a mix of generations.

    Bump SCORER_VERSION whenever match_resumes' math changes.
    """
    if not resumes:
        return ""
    h = hashlib.sha1()
    for name in sorted(resumes):
        h.update(name.encode("utf-8", "ignore"))
        h.update(b"\0")
        h.update(hashlib.sha1(resumes[name].encode("utf-8", "ignore")).digest())
    # Semantic and keyword-only scores use different weights, so they must not
    # share cache entries (installing sentence-transformers used to silently mix
    # them). The mode goes AFTER the version prefix because the dashboard's
    # purge keeps rows by "<SCORER_VERSION>:" prefix.
    mode = "sem1-" if _semantic_ready() else ""
    return f"{SCORER_VERSION}:{mode}{h.hexdigest()[:12]}"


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
