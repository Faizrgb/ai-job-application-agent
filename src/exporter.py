"""Export tracked jobs & applications into downloadable PDF, Word (.docx), and Excel (.xlsx) reports."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from src.models import OpportunityRecord


def _clean(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", " ", str(val).replace("\ufffd", "-")).strip()


def _esc(val: str | None) -> str:
    return _clean(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def export_excel(records: list[OpportunityRecord], out_path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    headers = [
        "ID", "Status", "Track", "Organization", "Role / Position",
        "Location", "Salary / Stipend", "Star Rating", "Contact Name",
        "Verified Email", "Address & Phone", "Requirements / JD", "Website / URL", "Sent At",
    ]
    widths = [7, 13, 13, 28, 32, 20, 22, 10, 22, 30, 36, 46, 30, 18]

    def write_tab(ws, rows: list[OpportunityRecord]) -> None:
        ws.append(headers)
        hf = PatternFill(start_color="0F2942", end_color="0F2942", fill_type="solid")
        hfont = Font(color="FFFFFF", bold=True, size=10)
        for col in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=col)
            c.fill = hf
            c.font = hfont
            c.alignment = Alignment(vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 24

        sent_fill = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
        alt_fill = PatternFill(start_color="F5F8FC", end_color="F5F8FC", fill_type="solid")
        for idx, r in enumerate(rows, start=2):
            ws.append([
                r.id, r.status.upper(), r.track, _clean(r.organization),
                _clean(r.role_or_research_area), _clean(r.location),
                _clean(r.salary_or_stipend), round(r.star_rating, 1),
                _clean(r.contact_name), _clean(r.contact_email),
                _clean(r.contact_phone_or_address), _clean(r.key_requirements or r.fit_reason),
                _clean(r.source_url).split("#")[0], _clean(r.sent_at)[:16],
            ])
            fill = sent_fill if r.status == "sent" else (alt_fill if idx % 2 == 0 else None)
            for col in range(1, len(headers) + 1):
                c = ws.cell(row=idx, column=col)
                c.alignment = Alignment(vertical="top", wrap_text=True)
                if fill:
                    c.fill = fill
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    sent = [r for r in records if r.status == "sent"]
    private = [r for r in records if r.track == "private_job" and r.status != "sent"]
    academic = [r for r in records if r.track != "private_job" and r.status != "sent"]

    ws1 = wb.active
    ws1.title = "Applied_Sent"
    write_tab(ws1, sent)
    write_tab(wb.create_sheet("Private_Jobs_Queue"), private)
    write_tab(wb.create_sheet("Academic_Research_Queue"), academic)
    wb.save(out_path)
    return out_path


def export_docx(records: list[OpportunityRecord], out_path: Path, candidate_name: str = "Candidate") -> Path:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    from docx.shared import Inches, Pt, RGBColor

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Inches(0.55)
        sec.bottom_margin = Inches(0.55)
        sec.left_margin = Inches(0.5)
        sec.right_margin = Inches(0.5)

    sent_cnt = sum(1 for r in records if r.status == "sent")
    doc.add_heading("Job Application Tracker & Verified Opportunities Report", level=0)
    p = doc.add_paragraph(
        f"Candidate: {candidate_name}  |  Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}  |  "
        f"Total Tracked: {len(records)}  |  Sent: {sent_cnt}"
    )
    p.runs[0].font.size = Pt(9.5)

    t = doc.add_table(rows=1, cols=6)
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    hdrs = ["ID / Status", "Organization & Location", "Position & Salary", "Contact & Email", "Address & Phone", "Requirements / JD"]
    for j, h in enumerate(hdrs):
        c = t.rows[0].cells[j]
        c._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="0F2942"/>'))
        r = c.paragraphs[0].add_run(h)
        r.bold = True
        r.font.size = Pt(8)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    for idx, rec in enumerate(records, 1):
        row = t.add_row()
        bg = "E8F5E9" if rec.status == "sent" else ("F8FAFC" if idx % 2 == 0 else "FFFFFF")
        vals = [
            f"#{rec.id}\n{rec.status.upper()}\n{rec.track}",
            f"{_clean(rec.organization)}\n{_clean(rec.location)}",
            f"{_clean(rec.role_or_research_area)}\n{_clean(rec.salary_or_stipend)}",
            f"{_clean(rec.contact_name)}\n{_clean(rec.contact_email)}",
            _clean(rec.contact_phone_or_address),
            _clean(rec.key_requirements or rec.fit_reason),
        ]
        for j, v in enumerate(vals):
            c = row.cells[j]
            c._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{bg}"/>'))
            run = c.paragraphs[0].add_run(v)
            run.font.size = Pt(7.5)
            if j == 1:
                run.bold = True

    doc.save(out_path)
    return out_path


def export_pdf(records: list[OpportunityRecord], out_path: Path, candidate_name: str = "Candidate") -> Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=12 * mm, bottomMargin=12 * mm,
        title="Job Application Tracker Report",
    )
    styles = getSampleStyleSheet()
    s_t = ParagraphStyle("T", parent=styles["Heading1"], fontSize=14, leading=18, textColor=colors.HexColor("#0F2942"), spaceAfter=4)
    s_sub = ParagraphStyle("Sub", parent=styles["Normal"], fontSize=8.5, leading=11, textColor=colors.HexColor("#475569"), spaceAfter=8)
    s_c = ParagraphStyle("C", parent=styles["Normal"], fontSize=7, leading=9, textColor=colors.HexColor("#1E293B"))
    s_h = ParagraphStyle("H", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.2, leading=9, textColor=colors.white)

    sent_cnt = sum(1 for r in records if r.status == "sent")
    story = [
        Paragraph("Job Application Tracker &amp; Verified Opportunities Report", s_t),
        Paragraph(
            f"<b>Candidate:</b> {_esc(candidate_name)} &nbsp;|&nbsp; <b>Generated:</b> {datetime.now().strftime('%Y-%m-%d %H:%M')} &nbsp;|&nbsp; "
            f"<b>Total:</b> {len(records)} &nbsp;|&nbsp; <b>Sent:</b> {sent_cnt}",
            s_sub,
        ),
    ]

    data = [[
        Paragraph("ID / Status", s_h),
        Paragraph("Organization &amp; Location", s_h),
        Paragraph("Position &amp; Salary", s_h),
        Paragraph("Contact &amp; Email", s_h),
        Paragraph("Address / Phone &amp; JD", s_h),
    ]]
    ts = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F2942")),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]
    for idx, rec in enumerate(records, 1):
        bg = colors.HexColor("#E8F5E9") if rec.status == "sent" else (colors.HexColor("#F8FAFC") if idx % 2 == 0 else colors.white)
        ts.append(("BACKGROUND", (0, idx), (-1, idx), bg))
        data.append([
            Paragraph(f"<b>#{rec.id}</b><br/>{_esc(rec.status.upper())}<br/>{_esc(rec.track)}", s_c),
            Paragraph(f"<b>{_esc(rec.organization)}</b><br/>{_esc(rec.location)}", s_c),
            Paragraph(f"<b>{_esc(rec.role_or_research_area)}</b><br/>{_esc(rec.salary_or_stipend)}", s_c),
            Paragraph(f"{_esc(rec.contact_name)}<br/><b>{_esc(rec.contact_email)}</b>", s_c),
            Paragraph(f"{_esc(rec.contact_phone_or_address)}<br/>{_esc((rec.key_requirements or rec.fit_reason)[:240])}", s_c),
        ])

    t = Table(data, colWidths=[22 * mm, 36 * mm, 38 * mm, 38 * mm, 56 * mm], repeatRows=1)
    t.setStyle(TableStyle(ts))
    story.append(t)
    doc.build(story)
    return out_path
