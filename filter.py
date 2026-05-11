import re
from datetime import datetime, timedelta, timezone

TARGET_ROLE_PATTERNS = [
    re.compile(r"\bjava\b.{0,30}\b(developer|engineer|dev)\b", re.I),
    re.compile(r"\bsoftware\s+(engineer|developer|dev)\b", re.I),
    re.compile(r"\bfull[\s\-]?stack\b", re.I),
    re.compile(r"\bback[\s\-]?end\b", re.I),
    re.compile(r"\bfront[\s\-]?end\b", re.I),
    re.compile(r"\b(ai|ml|machine\s+learning)\s+(engineer|developer|dev|researcher)\b", re.I),
    re.compile(r"\bpython\s+(developer|engineer)\b", re.I),
    re.compile(r"\bnode\.?js?\s+(developer|engineer)\b", re.I),
    re.compile(r"\breact\s+(developer|engineer)\b", re.I),
    re.compile(r"\bspring\s+(developer|engineer)\b", re.I),
]

US_STATE_ABBREVS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}

US_LOCATION_KEYWORDS = [
    "united states", "usa", " us ", "u.s.", "u.s.a",
    "new york", "san francisco", "los angeles", "seattle", "boston", "chicago",
    "austin", "denver", "atlanta", "miami", "washington", "san jose", "dallas",
    "houston", "portland", "philadelphia", "minneapolis", "detroit", "phoenix",
    "remote - us", "remote, us", "remote us", "us remote", "anywhere in us",
    "anywhere in the us", "remote (us)", "remote (united states)",
    "san diego", "nashville", "charlotte", "raleigh", "salt lake city",
    "pittsburgh", "indianapolis", "columbus", "kansas city",
]

_US_STATE_RE = re.compile(
    r",\s*(" + "|".join(US_STATE_ABBREVS) + r")\b"
)


def matches_role(title: str) -> bool:
    if not title:
        return False
    return any(p.search(title) for p in TARGET_ROLE_PATTERNS)


def is_us_job(location: str) -> bool:
    if not location:
        return False
    loc_lower = location.lower()
    if any(kw in loc_lower for kw in US_LOCATION_KEYWORDS):
        return True
    # ", NY" / ", CA" style
    if _US_STATE_RE.search(location):
        return True
    # Plain "Remote" with no country hint — include it (remote-first companies are often US-eligible)
    if loc_lower in ("remote", "worldwide", "global", "anywhere"):
        return True
    return False


def is_recent(posted_at: datetime, days: int = 5) -> bool:
    if posted_at is None:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return posted_at >= cutoff


def apply_filters(jobs: list[dict], days: int = 5) -> list[dict]:
    return [
        j for j in jobs
        if matches_role(j.get("title", ""))
        and is_us_job(j.get("location", ""))
        and is_recent(j.get("posted_at"), days)
    ]
