"""PDF export of application history. Used by the Analytics page."""

import io
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak,
)

STATUS_COLORS = {
    "saved":     colors.HexColor("#64748b"),
    "applied":   colors.HexColor("#2563eb"),
    "interview": colors.HexColor("#ea580c"),
    "offer":     colors.HexColor("#16a34a"),
    "rejected":  colors.HexColor("#dc2626"),
}


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "Title", parent=base["Title"],
            fontName="Helvetica-Bold", fontSize=22, textColor=colors.HexColor("#0f172a"),
            spaceAfter=6, alignment=0,
        ),
        "subtitle": ParagraphStyle(
            "Subtitle", parent=base["Normal"],
            fontName="Helvetica", fontSize=10, textColor=colors.HexColor("#64748b"),
            spaceAfter=16,
        ),
        "h2": ParagraphStyle(
            "H2", parent=base["Heading2"],
            fontName="Helvetica-Bold", fontSize=14, textColor=colors.HexColor("#1e293b"),
            spaceBefore=10, spaceAfter=8,
        ),
        "body": ParagraphStyle(
            "Body", parent=base["Normal"],
            fontName="Helvetica", fontSize=9, textColor=colors.HexColor("#1e293b"),
            leading=12,
        ),
        "meta": ParagraphStyle(
            "Meta", parent=base["Normal"],
            fontName="Helvetica", fontSize=8, textColor=colors.HexColor("#64748b"),
            leading=11,
        ),
    }


def _stats_table(stats: dict) -> Table:
    counts = stats.get("counts", {})
    data = [["Total", "Saved", "Applied", "Interview", "Offer", "Rejected",
             "Response Rate", "Offer Rate"]]
    data.append([
        stats.get("total", 0),
        counts.get("saved", 0),
        counts.get("applied", 0),
        counts.get("interview", 0),
        counts.get("offer", 0),
        counts.get("rejected", 0),
        f"{stats.get('response_rate', 0)}%",
        f"{stats.get('offer_rate', 0)}%",
    ])
    t = Table(data, hAlign="LEFT", colWidths=[0.85 * inch] * 8)
    t.setStyle(TableStyle([
        ("BACKGROUND",   (0, 0), (-1, 0), colors.HexColor("#1e293b")),
        ("TEXTCOLOR",    (0, 0), (-1, 0), colors.white),
        ("FONTNAME",     (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE",     (0, 0), (-1, -1), 8),
        ("ALIGN",        (0, 0), (-1, -1), "CENTER"),
        ("VALIGN",       (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING",   (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 6),
        ("GRID",         (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
        ("BACKGROUND",   (0, 1), (-1, 1), colors.HexColor("#f8fafc")),
        ("FONTNAME",     (0, 1), (-1, 1), "Helvetica-Bold"),
    ]))
    return t


def _truncate(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _applications_table(jobs: list[dict]) -> Table:
    header = ["Company", "Title", "Location", "Status", "Source", "Posted", "Notes"]
    rows: list[list] = [header]
    for j in jobs:
        rows.append([
            _truncate(j.get("company", ""), 22),
            _truncate(j.get("title", ""), 38),
            _truncate(j.get("location", "") or "Remote", 22),
            (j.get("status") or "").title(),
            (j.get("source") or "").title(),
            (j.get("posted_at") or "")[:10],
            _truncate(j.get("notes", ""), 50),
        ])

    col_widths = [1.2 * inch, 2.1 * inch, 1.2 * inch, 0.7 * inch,
                  0.85 * inch, 0.75 * inch, 1.6 * inch]
    t = Table(rows, colWidths=col_widths, repeatRows=1)

    style = [
        ("BACKGROUND",     (0, 0), (-1, 0), colors.HexColor("#0f172a")),
        ("TEXTCOLOR",      (0, 0), (-1, 0), colors.white),
        ("FONTNAME",       (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE",       (0, 0), (-1, -1), 7.5),
        ("ALIGN",          (0, 0), (-1, -1), "LEFT"),
        ("VALIGN",         (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING",     (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING",  (0, 0), (-1, -1), 4),
        ("LEFTPADDING",    (0, 0), (-1, -1), 5),
        ("RIGHTPADDING",   (0, 0), (-1, -1), 5),
        ("GRID",           (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e8f0")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#f8fafc")]),
    ]
    # Color the status cell per row
    for i, j in enumerate(jobs, start=1):
        c = STATUS_COLORS.get(j.get("status"), colors.HexColor("#475569"))
        style.append(("TEXTCOLOR", (3, i), (3, i), c))
        style.append(("FONTNAME",  (3, i), (3, i), "Helvetica-Bold"))
    t.setStyle(TableStyle(style))
    return t


def build_pdf(stats: dict, jobs: list[dict], applied_only: bool = False) -> bytes:
    """Render the report to a bytes buffer."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        leftMargin=0.5 * inch, rightMargin=0.5 * inch,
        topMargin=0.55 * inch, bottomMargin=0.55 * inch,
        title="Job Application History",
    )

    styles = _styles()
    title_label = "Application History" if applied_only else "Job Pipeline Report"
    subtitle = (
        f"Generated {datetime.now().strftime('%B %d, %Y at %I:%M %p')}  ·  "
        f"{len(jobs)} record{'s' if len(jobs) != 1 else ''}"
    )

    flow = [
        Paragraph(title_label, styles["title"]),
        Paragraph(subtitle, styles["subtitle"]),
        Paragraph("Pipeline Summary", styles["h2"]),
        _stats_table(stats),
        Spacer(1, 0.25 * inch),
        Paragraph("Records", styles["h2"]),
    ]

    if not jobs:
        flow.append(Paragraph("No records to display.", styles["body"]))
    else:
        flow.append(_applications_table(jobs))

    doc.build(flow)
    return buf.getvalue()
