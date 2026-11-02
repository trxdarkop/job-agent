"""
Scoring checks: keyword-boundary correctness, language fit, and the real
distribution across every job in jobs.db.

    python tests/test_scoring.py
"""
import pathlib
import sqlite3
import statistics
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from resume_matcher import (  # noqa: E402
    SCORER_VERSION, _detect_lang, load_resumes, match_resumes, scorer_cache_key,
)

RESULTS: list[tuple[bool, str]] = []


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


def test_boundaries():
    print("\n── keyword boundaries (the old substring bugs) ──")
    # "ai " used to match all of these — 84% of its hits were false positives.
    for word in ("openai", "Chennai", "Mumbai", "Dubai", "devai"):
        check(f"'{word}' is not an AI job", _detect_lang(word), "generic")
    # " java " required literal spaces, so these were missed entirely.
    check("'Java\\nDeveloper' is java", _detect_lang("Java\nDeveloper"), "java")
    check("'Java/Spring' is java", _detect_lang("Java/Spring Boot"), "java")
    # The point is the boundary, not the bucket: "java" must not match inside
    # "javascript". Which bucket it lands in otherwise is not what's under test.
    check("'javascript' is NOT java", _detect_lang("javascript engineer") != "java", True)
    check("real python job detected", _detect_lang("Senior Python Django engineer"), "ai_python")
    check("real AI job detected", _detect_lang("LLM and RAG engineer, langchain"), "ai_python")

    print("\n── branch-order bug: frontend job that also mentions AI ──")
    jd = "Frontend React Engineer. Build UI for our AI product. TypeScript, CSS."
    check("resolves to frontend, not ai_python", _detect_lang(jd), "frontend")


def test_cache_key():
    print("\n── cache key ──")
    a = {"x.pdf": "hello world"}
    b = {"x.pdf": "hello world"}
    c = {"x.pdf": "different text"}
    check("stable for identical content", scorer_cache_key(a), scorer_cache_key(b))
    check("changes when a resume's CONTENT changes",
          scorer_cache_key(a) != scorer_cache_key(c), True)
    check("carries the scorer version", scorer_cache_key(a).startswith(SCORER_VERSION + ":"), True)
    check("empty for no resumes", scorer_cache_key({}), "")


def test_distribution():
    print("\n── distribution over every job in jobs.db ──")
    db = ROOT / "jobs.db"
    if not db.exists():
        print("  (jobs.db missing — skipping)")
        return
    resumes = load_resumes()
    if not resumes:
        print("  (no resumes — skipping)")
        return

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, title, company, description_snippet FROM applications"
    ).fetchall()
    con.close()

    scores, winners = [], {}
    for r in rows:
        job = {"title": r["title"], "company": r["company"],
               "description_snippet": r["description_snippet"] or ""}
        m = match_resumes(job, resumes)
        if not m:
            continue
        name, score, _ = m[0]
        scores.append(score)
        winners[name] = winners.get(name, 0) + 1

    n = len(scores)
    at_one = sum(1 for s in scores if s >= 0.999)
    over70 = sum(1 for s in scores if s >= 0.70)
    print(f"  scored {n} jobs")
    print(f"  mean={statistics.mean(scores):.3f}  median={statistics.median(scores):.3f}  "
          f"min={min(scores):.3f}  max={max(scores):.3f}")
    print(f"  at exactly 1.00: {at_one}   (was 58 before the rescale)")
    print(f"  >= 0.70:         {over70} / {n} ({100*over70//n}%)   (was 331/500 = 66%)")
    print("  winning resume:")
    for name, cnt in sorted(winners.items(), key=lambda kv: -kv[1]):
        print(f"     {cnt:5}  {name}")

    check("nothing saturates at 1.00", at_one, 0)
    check("high-match is now selective (<40%)", over70 * 100 // n < 40, True)
    check("scores stay in [0,1]", min(scores) >= 0 and max(scores) <= 1, True)


def main():
    print("=" * 62)
    print("Resume scoring suite")
    print("=" * 62)
    test_boundaries()
    test_cache_key()
    test_distribution()
    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
