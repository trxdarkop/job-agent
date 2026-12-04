"""
Read/append jobs in the "Job Queue" Google Sheet via its Apps Script web app
(sheet/apps_script.gs).

Stdlib only: build_feed.py --check-budget calls fetch_state() before
`pip install`. urllib follows Apps Script's POST -> 302 -> GET redirect itself.
"""
import json
import urllib.error
import urllib.request

# Must match HEADERS in sheet/apps_script.gs.
COLUMNS = ["Status", "Apply link", "Job title", "Company", "Use resume", "Match", "Apply type",
           "H1B", "Location", "Posted", "Added (ET)", "Notes", "Job ID"]

H1B_SHORT = {"heavy": "Frequent", "active": "Active", "moderate": "Some",
             "historical": "Past", "rare": "Rare", "none": "None found"}
EASE_SHORT = {"easy": "Quick apply", "unknown": "External site", "account": "Account required"}


class SheetError(RuntimeError):
    pass


def _post(url: str, payload: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise SheetError(f"sheet web app returned HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise SheetError(f"couldn't reach the sheet web app: {e.reason}") from None
    try:
        data = json.loads(body)
    except ValueError:
        # An HTML page here usually means the deployment's access isn't "Anyone".
        raise SheetError("sheet web app didn't return JSON — check the deployment's "
                         "'Who has access' is set to Anyone") from None
    if not data.get("ok"):
        raise SheetError(f"sheet web app refused the request: {data.get('error', 'unknown error')}")
    return data


def fetch_state(url: str, secret: str) -> list[dict]:
    """Every existing row as a dict (id, company, title, added, status, apply_url, ...)."""
    return _post(url, {"secret": secret, "action": "state"}).get("rows", [])


def append_rows(url: str, secret: str, rows: list[list[str]]) -> dict:
    if not rows:
        return {"appended": 0}
    return _post(url, {"secret": secret, "action": "append", "rows": rows})


def _cell(value) -> str:
    s = "" if value is None else str(value)
    # Third-party text starting with these would run as a formula in Sheets.
    if s[:1] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def to_sheet_row(record: dict, added_label: str) -> list[str]:
    """A build_feed record -> one row in COLUMNS order. Status and Notes start blank."""
    match = record.get("match")
    row = {
        "Status": "",
        "Apply link": record.get("apply_url", ""),
        "Job title": record.get("title", ""),
        "Company": record.get("company", ""),
        "Use resume": record.get("use_resume", ""),
        "Match": f"{round(float(match) * 100)}%" if match is not None else "",
        "Apply type": EASE_SHORT.get(record.get("apply_ease"), ""),
        "H1B": H1B_SHORT.get(record.get("h1b"), ""),
        "Location": record.get("location", ""),
        "Posted": (record.get("posted_at") or "")[:10],
        "Added (ET)": added_label,
        "Notes": "",
        "Job ID": record.get("id", ""),
    }
    return [_cell(row[c]) for c in COLUMNS]
