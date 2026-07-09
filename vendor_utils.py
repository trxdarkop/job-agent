import re

from sources import VENDOR_COMPANY_ALIASES


def _normalize(value: str) -> str:
    value = (value or "").lower()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _alias_pattern(alias: str) -> re.Pattern:
    parts = [re.escape(p) for p in _normalize(alias).split()]
    return re.compile(r"(?<![a-z0-9])" + r"[\s\-_./]*".join(parts) + r"(?![a-z0-9])", re.I)


_VENDOR_ALIAS_PATTERNS: list[tuple[str, str, re.Pattern]] = [
    (vendor, alias, _alias_pattern(alias))
    for vendor, aliases in VENDOR_COMPANY_ALIASES.items()
    for alias in aliases
]


def match_vendor(company: str = "", text: str = "") -> str:
    company_norm = _normalize(company)
    text = text or ""

    for vendor, aliases in VENDOR_COMPANY_ALIASES.items():
        vendor_norm = _normalize(vendor)
        if company_norm == vendor_norm or company_norm.startswith(vendor_norm + " "):
            return vendor
        for alias in aliases:
            alias_norm = _normalize(alias)
            if company_norm == alias_norm or company_norm.startswith(alias_norm + " "):
                return vendor

    # Search title/description text, but skip very short aliases like "S3"
    # unless they matched the company name above.
    for vendor, alias, pattern in _VENDOR_ALIAS_PATTERNS:
        if len(_normalize(alias)) < 4:
            continue
        if pattern.search(text):
            return vendor

    return ""


def extract_client_hint(text: str, vendor_name: str = "") -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return ""

    patterns = [
        r"\bclient\s*(?:name)?\s*[:\-]\s*([A-Z][A-Za-z0-9&.,'() /\-]{2,70})",
        r"\bend\s+client\s*[:\-]\s*([A-Z][A-Za-z0-9&.,'() /\-]{2,70})",
        r"\bfor\s+(?:our\s+)?client\s+([A-Z][A-Za-z0-9&.,'() /\-]{2,70})",
        r"\bwith\s+(?:our\s+)?client\s+([A-Z][A-Za-z0-9&.,'() /\-]{2,70})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        candidate = match.group(1)
        candidate = re.split(r"\s+(?:located|based|in|for|as|who|that)\b", candidate)[0]
        candidate = candidate.strip(" .,-;:|")
        if not candidate:
            continue
        if vendor_name and _normalize(candidate) == _normalize(vendor_name):
            continue
        if len(candidate) <= 70:
            return candidate

    return ""


def annotate_job_vendor(job: dict) -> dict:
    company = job.get("company", "") or ""
    text = " ".join(
        str(job.get(k, "") or "")
        for k in ("company", "title", "location", "description_snippet")
    )
    vendor_name = match_vendor(company=company, text=text)
    if vendor_name:
        job["is_vendor"] = 1
        job["vendor_name"] = vendor_name
        job["client_hint"] = extract_client_hint(text, vendor_name)
    else:
        job["is_vendor"] = 0
        job["vendor_name"] = ""
        job["client_hint"] = ""
    return job


def is_vendor_posting(job: dict) -> bool:
    if int(job.get("is_vendor") or 0) == 1:
        return True
    return bool(match_vendor(
        company=str(job.get("company", "") or ""),
        text=" ".join(str(job.get(k, "") or "") for k in ("title", "description_snippet")),
    ))
