import argparse
import logging
import subprocess
import sys
from datetime import date, datetime, timezone

# Windows terminals default to cp1252; reconfigure to UTF-8 so arrow/emoji chars render
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")


def _rel_time(dt) -> str:
    if not dt:
        return "unknown"
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    days = delta.days
    hours = delta.seconds // 3600
    if days == 0:
        return f"{hours}h ago" if hours > 0 else "just now"
    if days == 1:
        return "1 day ago"
    return f"{days} days ago"


def cmd_fetch(args):
    from aggregator import aggregate
    from tracker import upsert_jobs

    print(f"Fetching jobs (last {args.days} days)…")
    jobs, meta = aggregate(max_results=args.limit, days=args.days)

    if not jobs:
        print("No matching jobs found. Try --days 10 or check your internet connection.")
        return

    upsert_jobs(jobs)

    print(f"\nAggregated {meta['final']} jobs  (raw: {meta['raw_total']} → filtered: {meta['filtered']} → deduped: {meta['deduped']})")
    for source, count in meta["final_counts"].items():
        print(f"  {source.capitalize()}: {count}")
    print(f"\nSaved to jobs.db. Run 'python main.py dashboard' to browse.\n")

    print(f"{'#':<4} {'Company':<20} {'Title':<40} {'Location':<25} {'Posted'}")
    print("-" * 105)
    for i, job in enumerate(jobs[:30], 1):
        posted = _rel_time(job.get("posted_at"))
        company = (job.get("company") or "")[:19]
        title = (job.get("title") or "")[:39]
        location = (job.get("location") or "")[:24]
        print(f"{i:<4} {company:<20} {title:<40} {location:<25} {posted}")
    if len(jobs) > 30:
        print(f"  … and {len(jobs) - 30} more. Open the dashboard to see all.")


def cmd_dashboard(_args):
    from pathlib import Path
    script = str(Path(__file__).parent / "dashboard.py")
    cmd = [sys.executable, "-m", "streamlit", "run", script, "--server.port", "8502"]
    print("Opening dashboard at http://localhost:8502 …")
    subprocess.run(cmd)


def cmd_follow_ups(_args):
    from tracker import get_due_follow_ups

    due = get_due_follow_ups(date.today())
    if not due:
        print("No follow-ups due today.")
        return
    print(f"\n{'FOLLOW-UPS DUE TODAY':^80}")
    print("-" * 80)
    for job in due:
        overdue = ""
        if job.get("follow_up_date") and job["follow_up_date"] < date.today().isoformat():
            overdue = " [OVERDUE]"
        print(f"  {job['company']:<20} {job['title'][:35]:<35} {job['follow_up_date']}{overdue}")
        if job.get("notes"):
            print(f"    Notes: {job['notes'][:80]}")
    print()


def main():
    parser = argparse.ArgumentParser(description="US Tech Job Aggregator + Tracker")
    sub = parser.add_subparsers(dest="command")

    fetch_p = sub.add_parser("fetch", help="Fetch latest job postings and save to DB")
    fetch_p.add_argument("--days", type=int, default=5, help="Max age of postings in days (default: 5)")
    fetch_p.add_argument("--limit", type=int, default=50, help="Max results to keep (default: 50)")

    sub.add_parser("dashboard", help="Launch Streamlit dashboard at http://localhost:8502")
    sub.add_parser("follow-ups", help="Print today's due follow-ups")

    apply_p = sub.add_parser("auto-apply", help="Automatically apply to jobs using Playwright browser agent")
    apply_p.add_argument("--status", default="saved", choices=["saved", "all"], help="Which jobs to apply to")
    apply_p.add_argument("--source", default=None, help="Filter by source (e.g. greenhouse, workday, amazon)")

    args = parser.parse_args()

    if args.command == "fetch":
        cmd_fetch(args)
    elif args.command == "dashboard":
        cmd_dashboard(args)
    elif args.command == "follow-ups":
        cmd_follow_ups(args)
    elif args.command == "auto-apply":
        from auto_apply import run_auto_apply
        run_auto_apply(status_filter=args.status, source_filter=args.source)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
