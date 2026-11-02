"""
Browse-page grouping and sorting checks. Pure pandas — no Streamlit runtime,
no browser. Run: python tests/test_browse_grouping.py
"""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

# Import the helpers without executing the Streamlit page body.
import importlib.util  # noqa: E402
spec = importlib.util.spec_from_file_location("dash", ROOT / "dashboard.py")
dash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dash)

RESULTS = []


def check(name, got, want):
    ok = got == want
    RESULTS.append((ok, name))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   (got {got!r}, want {want!r})"))


def frame():
    """A company-skewed frame shaped like the real one."""
    rows = []
    for i in range(105):
        rows.append(("boeing%d" % i, "Boeing", "Engineer %d" % i, 3, "Onsite", "greenhouse"))
    for i in range(18):
        rows.append(("nvidia%d" % i, "NVIDIA", "ML Engineer %d" % i, 1, "Remote", "greenhouse"))
    for i in range(3):
        rows.append(("small%d" % i, "SmallCo %d" % i, "Dev", 2, "Remote", "lever"))
    df = pd.DataFrame(rows, columns=["id", "company", "title", "days_old", "work_type", "source"])
    df["posted_ts"] = pd.to_datetime("2026-08-30", utc=True)
    df["description_snippet"] = ""
    df["status"] = "saved"
    return df


def test_grouping():
    print("\n── company grouping ──")
    df = frame()
    scores = {"nvidia0": ("r.pdf", 0.84, {}), "boeing0": ("r.pdf", 0.61, {})}
    groups = dash._build_company_groups(df, scores)

    check("one row per company", len(groups), df["company"].nunique())
    boeing = groups[groups["company"] == "Boeing"].iloc[0]
    check("Boeing role count is its real total", int(boeing.roles), 105)
    nvidia = groups[groups["company"] == "NVIDIA"].iloc[0]
    check("NVIDIA best score from the score map", round(float(nvidia.best_score), 2), 0.84)
    check("NVIDIA remote count", int(nvidia.n_remote), 18)
    unscored = groups[groups["company"] == "SmallCo 0"].iloc[0]
    check("unscored company has n_scored 0", int(unscored.n_scored), 0)

    print("\n── company ordering ──")
    ordered, note = dash._order_company_groups(groups, "✨ Best match")
    check("best match puts NVIDIA (0.84) first", ordered.iloc[0]["company"], "NVIDIA")
    check("no fallback note when scores exist", note, "")

    # THE acceptance test: a 105-role company must not dominate the ordering.
    ordered_roles, _ = dash._order_company_groups(groups, "🏢 Most roles")
    check("most-roles sort puts Boeing first", ordered_roles.iloc[0]["company"], "Boeing")
    check("but best-match sort does NOT",
          dash._order_company_groups(groups, "✨ Best match")[0].iloc[0]["company"] != "Boeing", True)

    print("\n── unscored fallback ──")
    g2 = dash._build_company_groups(df, {})
    _, note2 = dash._order_company_groups(g2, "✨ Best match")
    check("falls back with a visible note", bool(note2), True)


def test_sorting():
    print("\n── job sorting ──")
    df = frame()
    scores = {"nvidia0": ("r.pdf", 0.84, {})}

    s1, note = dash._sort_jobs(df, "✨ Best match", scores)
    check("best match sorts scored job to top", s1.iloc[0]["id"], "nvidia0")
    check("no note when scores present", note, "")

    s2, note2 = dash._sort_jobs(df, "✨ Best match", {})
    check("no scores → visible fallback note", bool(note2), True)
    check("no scores → still sorted (not raw order)",
          s2["days_old"].is_monotonic_increasing, True)

    # Determinism: same input must give identical order every time.
    a, _ = dash._sort_jobs(df, "🆕 Newest", {})
    b, _ = dash._sort_jobs(df.sample(frac=1, random_state=7), "🆕 Newest", {})
    check("newest sort is deterministic regardless of input order",
          a["id"].tolist() == b["id"].tolist(), True)

    o, _ = dash._sort_jobs(df, "🕒 Oldest", {})
    check("oldest sort reverses newest", o.iloc[0]["days_old"], 3)


def test_posted_at_parsing():
    """
    Regression guard for the bug that made Browse show ~11% of the database.

    pandas infers ONE datetime format from the first value and coerces the rest
    to NaT. posted_at holds four ISO shapes, so the naive call silently dropped
    3,870 of 4,339 rows — they became days_old=999 and the day filter removed them.
    """
    print("\n── posted_at parsing ──")
    shapes = pd.Series([
        "2026-08-31T14:11:44+00:00",           # offset, no microseconds
        "2026-08-31T14:18:01-04:00",           # NEGATIVE offset (all of Greenhouse)
        "2026-08-31T22:24:22.268673+00:00",    # microseconds (Workday/Ashby)
        "2026-08-31T09:00:00",                 # naive
    ])
    fixed = dash._parse_posted(shapes)
    check("all four ISO shapes parse", int(fixed.isna().sum()), 0)

    # Prove the old call really does fail, so this test is meaningful.
    naive = pd.to_datetime(shapes, errors="coerce", utc=True)
    check("the un-fixed call still drops rows (bug is real)",
          int(naive.isna().sum()) > 0, True)

    print("\n── against the real database ──")
    db = ROOT / "jobs.db"
    if not db.exists():
        print("  (jobs.db missing — skipping)")
        return
    import sqlite3
    con = sqlite3.connect(db)
    rows = [r[0] for r in con.execute(
        "select posted_at from applications order by posted_at desc")]
    con.close()
    if not rows:
        return
    s = pd.Series(rows)
    parsed = dash._parse_posted(s)
    n_bad = int(parsed.isna().sum())
    print(f"  {len(s) - n_bad:,} of {len(s):,} rows parse")
    check("every row in the real DB parses", n_bad, 0)

    old_bad = int(pd.to_datetime(s, errors="coerce", utc=True).isna().sum())
    print(f"  (before the fix: {old_bad:,} rows would be silently dropped)")
    check("the fix actually recovers rows", old_bad > n_bad, True)


def test_slug():
    print("\n── widget key slugs ──")
    check("slug is stable", dash._company_slug("NVIDIA"), dash._company_slug("NVIDIA"))
    check("slug differs per company",
          dash._company_slug("NVIDIA") != dash._company_slug("Boeing"), True)
    check("slug is key-safe (alnum only)", dash._company_slug("A & B, Inc.").isalnum(), True)


def main():
    print("=" * 62)
    print("Browse grouping suite")
    print("=" * 62)
    test_grouping()
    test_sorting()
    test_posted_at_parsing()
    test_slug()
    failed = [n for ok, n in RESULTS if not ok]
    print("\n" + "=" * 62)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print(f"  ✗ {n}")
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
