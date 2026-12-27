"""Generate human-friendly interactive HTML tickbox checklist and Markdown checkbox document for review."""

from __future__ import annotations

import html
import json
from pathlib import Path

from src.models import OpportunityRecord

TRACK_META = [
    ("private_job", "Private Sector — Biotech, Clinical Genomics & Life-Sciences Consulting", "🏢"),
    ("govt_project", "Govt & Academic Open Research Projects (AIIMS / JNU / CSIR / DBT / ICMR)", "🏛️"),
    ("faculty_pi", "Faculty & Professor (PI) Direct Research Outreach", "🎓"),
]

CAUTION_EMAIL_HINTS = (
    ("accommodations", "Caution: Accommodations inbox, not HR"),
    ("amupro@", "Caution: University PRO inbox, not professor's direct email"),
    ("social@", "Caution: Social media inbox, not HR"),
    ("info@", "Note: General info@ inbox (not direct HR/PI)"),
    ("connect@", "Note: General contact inbox"),
)


def _get_email_caution(rec: OpportunityRecord) -> str:
    em = (rec.contact_email or "").lower()
    for token, msg in CAUTION_EMAIL_HINTS:
        if token in em:
            return msg
    if rec.track == "faculty_pi" and rec.contact_name:
        # Check if any token of professor's last/first name appears in the email local part
        local = em.split("@")[0] if "@" in em else ""
        name_tokens = [
            tok.lower()
            for tok in rec.contact_name.replace(".", " ").split()
            if len(tok) >= 3 and tok.lower() not in {"prof", "professor", "dr", "md", "phd"}
        ]
        if name_tokens and not any(tok in local for tok in name_tokens):
            return f"Caution: Email '{rec.contact_email}' may not belong directly to {rec.contact_name}"
    if "aggregator" in (rec.organization or "").lower() or "placementindia" in (rec.source_url or "").lower():
        return "Caution: Job aggregator page, not direct employer"
    return ""


def export_markdown_checklist(
    records_by_track: dict[str, list[OpportunityRecord]],
    output_path: Path,
) -> Path:
    """Export a clean Markdown document with `- [ ]` tickboxes that can be ticked `[x]` and sent back."""
    lines: list[str] = [
        "# Shortlist Review Checklist — Tick `[x]` to Approve",
        "",
        "> **How to use:** Replace `[ ]` with `[x]` on the exact positions you want to apply to, save this file (or paste your ticked lines back in chat), and zero emails will be sent until you confirm.",
        "",
    ]

    for track_key, heading, _ in TRACK_META:
        recs = records_by_track.get(track_key, [])
        lines.append(f"## {heading} ({len(recs)})")
        lines.append("")
        if not recs:
            lines.append("_No shortlisted records in this track yet._")
            lines.append("")
            continue
        for rec in recs:
            tick = "x" if rec.approval_status == "YES" else " "
            caution = _get_email_caution(rec)
            north_tag = " | North India" if rec.is_north_india else ""
            lines.append(
                f"- [{tick}] **ID {rec.id}** | **Fit {rec.fit_score}/100** | **{rec.organization}** — {rec.role_or_research_area}"
            )
            lines.append(
                f"  - **Contact:** {rec.contact_name or 'Not named'} (`{rec.contact_email}`)"
                + (f" | **Phone/Addr:** {rec.contact_phone_or_address}" if rec.contact_phone_or_address else "")
            )
            lines.append(
                f"  - **Location:** {rec.location or 'Not specified'}{north_tag} | **Pay/Stipend:** {rec.salary_or_stipend} | **Status:** {rec.open_status}"
                + (f" (Deadline: {rec.deadline})" if rec.deadline else "")
            )
            if rec.fit_reason:
                lines.append(f"  - **Why it fits:** {rec.fit_reason}")
            if caution:
                lines.append(f"  - **⚠️ {caution}**")
            lines.append(f"  - **Source:** {rec.source_url}")
            lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path


def export_html_checklist(
    records_by_track: dict[str, list[OpportunityRecord]],
    output_path: Path,
) -> Path:
    """
    Export a self-contained, interactive HTML tickbox checklist that opens in Chrome/Edge
    (on Windows 11 or phone), lets the user tick boxes comfortably, and either:
      1) Click 'Download Approved File' -> saves `approved_selection.json`
      2) Click 'Copy Approved List for Chat' -> paste straight back into chat!
    """
    sections_html: list[str] = []
    all_meta_js: list[dict[str, object]] = []

    for track_key, heading, icon in TRACK_META:
        recs = records_by_track.get(track_key, [])
        cards_html: list[str] = []
        for rec in recs:
            rec_id = rec.id or 0
            checked = "checked" if rec.approval_status == "YES" else ""
            caution = _get_email_caution(rec)
            score_cls = "score-high" if rec.fit_score >= 80 else ("score-mid" if rec.fit_score >= 65 else "score-low")

            all_meta_js.append(
                {
                    "id": rec_id,
                    "track": track_key,
                    "organization": rec.organization,
                    "role": rec.role_or_research_area,
                    "contact_email": rec.contact_email,
                    "contact_name": rec.contact_name,
                }
            )

            badges = [f'<span class="badge {score_cls}">Fit {rec.fit_score}/100</span>']
            if rec.is_north_india:
                badges.append('<span class="badge badge-north">North India</span>')
            if rec.is_high_value_project:
                badges.append('<span class="badge badge-project">High-Value Project</span>')
            badges.append(f'<span class="badge badge-status">{html.escape(rec.open_status)}</span>')
            if rec.deadline and rec.deadline not in {"Active Lab", "Rolling"}:
                badges.append(f'<span class="badge badge-deadline">Deadline: {html.escape(rec.deadline)}</span>')

            caution_html = (
                f'<div class="caution-box">⚠️ {html.escape(caution)}</div>' if caution else ""
            )

            dept_line = (
                f'<div class="meta-line"><strong>Department / Lab:</strong> {html.escape(rec.department_or_lab)}</div>'
                if rec.department_or_lab
                else ""
            )
            addr_line = (
                f'<div class="meta-line"><strong>Address / Phone:</strong> {html.escape(rec.contact_phone_or_address)}</div>'
                if rec.contact_phone_or_address
                else ""
            )

            card = f"""
            <label class="card" data-id="{rec_id}" data-track="{track_key}" for="chk_{rec_id}">
              <div class="card-top">
                <div class="tick-wrap">
                  <input type="checkbox" class="approve-box" id="chk_{rec_id}" value="{rec_id}" {checked} onchange="updateCounts()" />
                  <span class="id-tag">ID #{rec_id}</span>
                </div>
                <div class="card-title-block">
                  <div class="org-name">{html.escape(rec.organization)}</div>
                  <div class="role-name">{html.escape(rec.role_or_research_area)}</div>
                  <div class="badge-row">{''.join(badges)}</div>
                </div>
              </div>
              {caution_html}
              <div class="card-grid">
                <div class="meta-line"><strong>Email:</strong> <code>{html.escape(rec.contact_email)}</code></div>
                <div class="meta-line"><strong>Contact Person:</strong> {html.escape(rec.contact_name or 'Not named on page')}</div>
                <div class="meta-line"><strong>Location:</strong> {html.escape(rec.location or 'Not specified')}</div>
                <div class="meta-line"><strong>Pay / Stipend:</strong> {html.escape(rec.salary_or_stipend)}</div>
                <div class="meta-line"><strong>NET / GATE:</strong> {html.escape(rec.net_gate_required)}</div>
                {dept_line}
                {addr_line}
              </div>
              <div class="fit-reason"><strong>Why it matches your CV:</strong> {html.escape(rec.fit_reason)}</div>
              <div class="source-row">
                <a href="{html.escape(rec.source_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">Open Original Source Page ↗</a>
              </div>
            </label>
            """
            cards_html.append(card)

        empty_msg = '<div class="empty">No shortlisted entries in this category yet.</div>'
        sections_html.append(
            f"""
            <section class="track-section" data-section="{track_key}">
              <div class="section-header">
                <h2>{icon} {html.escape(heading)} <span class="count-pill">{len(recs)}</span></h2>
                <div class="section-actions">
                  <button type="button" class="btn-mini" onclick="setTrackSelection('{track_key}', true)">Tick All</button>
                  <button type="button" class="btn-mini" onclick="setTrackSelection('{track_key}', false)">Clear All</button>
                </div>
              </div>
              {''.join(cards_html) if cards_html else empty_msg}
            </section>
            """
        )

    doc_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Job & Research Shortlist — Tickbox Review Checklist</title>
  <style>
    :root {{
      --bg: #f4f6f9;
      --card: #ffffff;
      --text: #1b2430;
      --muted: #5a6778;
      --border: #d8e0ea;
      --accent: #1d4ed8;
      --accent-soft: #eff6ff;
      --green: #15803d;
      --green-bg: #dcfce7;
      --amber: #b45309;
      --amber-bg: #fef3c7;
      --red: #b91c1c;
      --red-bg: #fee2e2;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px 16px 110px;
      font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    .container {{ max-width: 1020px; margin: 0 auto; }}
    header {{
      background: linear-gradient(135deg, #0f172a, #1e3a8a);
      color: #fff;
      padding: 22px 26px;
      border-radius: 14px;
      margin-bottom: 22px;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.14);
    }}
    header h1 {{ margin: 0 0 6px; font-size: 1.45rem; }}
    header p {{ margin: 0; color: #dbeafe; font-size: 0.94rem; }}
    .track-section {{ margin-bottom: 28px; }}
    .section-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 12px;
      border-bottom: 2px solid var(--border);
      padding-bottom: 8px;
    }}
    .section-header h2 {{ margin: 0; font-size: 1.12rem; color: #0f172a; }}
    .count-pill {{
      display: inline-block;
      background: #e2e8f0;
      color: #334155;
      border-radius: 999px;
      padding: 2px 10px;
      font-size: 0.85rem;
      margin-left: 6px;
    }}
    .btn-mini {{
      border: 1px solid var(--border);
      background: #fff;
      color: var(--text);
      padding: 5px 11px;
      border-radius: 7px;
      cursor: pointer;
      font-size: 0.82rem;
      font-weight: 600;
    }}
    .btn-mini:hover {{ background: #eef2ff; border-color: var(--accent); }}
    .card {{
      display: block;
      background: var(--card);
      border: 2px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
      margin-bottom: 12px;
      cursor: pointer;
      transition: border-color 0.15s, box-shadow 0.15s, background 0.15s;
    }}
    .card:hover {{ border-color: #93c5fd; box-shadow: 0 3px 12px rgba(30, 58, 138, 0.08); }}
    .card.is-checked {{
      border-color: var(--green);
      background: #f6fef9;
      box-shadow: 0 3px 14px rgba(21, 128, 61, 0.12);
    }}
    .card-top {{ display: flex; align-items: flex-start; gap: 14px; }}
    .tick-wrap {{
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 5px;
      padding-top: 2px;
    }}
    .approve-box {{
      width: 24px;
      height: 24px;
      accent-color: var(--green);
      cursor: pointer;
    }}
    .id-tag {{ font-size: 0.75rem; font-weight: 700; color: var(--muted); }}
    .card-title-block {{ flex: 1; }}
    .org-name {{ font-size: 1.05rem; font-weight: 700; color: #0f172a; }}
    .role-name {{ font-size: 0.94rem; color: #334155; margin-top: 2px; }}
    .badge-row {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }}
    .badge {{
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 0.76rem;
      font-weight: 700;
    }}
    .score-high {{ background: var(--green-bg); color: var(--green); }}
    .score-mid {{ background: var(--amber-bg); color: var(--amber); }}
    .score-low {{ background: var(--red-bg); color: var(--red); }}
    .badge-north {{ background: #dbeafe; color: #1e40af; }}
    .badge-project {{ background: #ede9fe; color: #5b21b6; }}
    .badge-status {{ background: #e2e8f0; color: #334155; }}
    .badge-deadline {{ background: #ffedd5; color: #9a3412; }}
    .caution-box {{
      margin-top: 10px;
      background: var(--amber-bg);
      color: #92400e;
      border-left: 4px solid #d97706;
      padding: 7px 12px;
      border-radius: 6px;
      font-size: 0.85rem;
      font-weight: 600;
    }}
    .card-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 6px 18px;
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px dashed #e2e8f0;
      font-size: 0.88rem;
    }}
    .meta-line code {{
      background: #f1f5f9;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 0.85rem;
      color: #0f172a;
    }}
    .fit-reason {{
      margin-top: 10px;
      font-size: 0.87rem;
      color: #334155;
      background: #f8fafc;
      padding: 8px 11px;
      border-radius: 8px;
    }}
    .source-row {{ margin-top: 9px; font-size: 0.84rem; }}
    .source-row a {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
    .source-row a:hover {{ text-decoration: underline; }}
    .empty {{
      background: #fff;
      border: 1px dashed var(--border);
      padding: 16px;
      border-radius: 10px;
      color: var(--muted);
    }}
    .action-bar {{
      position: fixed;
      bottom: 0;
      left: 0;
      right: 0;
      background: rgba(15, 23, 42, 0.96);
      color: #fff;
      padding: 14px 20px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      box-shadow: 0 -4px 20px rgba(0, 0, 0, 0.2);
      z-index: 99;
    }}
    .status-text {{ font-size: 0.95rem; font-weight: 600; }}
    .status-text span {{ color: #4ade80; font-size: 1.08rem; }}
    .bar-buttons {{ display: flex; gap: 10px; flex-wrap: wrap; }}
    .btn-primary {{
      background: #22c55e;
      color: #052e16;
      border: none;
      padding: 10px 16px;
      border-radius: 9px;
      font-weight: 700;
      cursor: pointer;
      font-size: 0.9rem;
    }}
    .btn-primary:hover {{ background: #4ade80; }}
    .btn-secondary {{
      background: #3b82f6;
      color: #fff;
      border: none;
      padding: 10px 16px;
      border-radius: 9px;
      font-weight: 700;
      cursor: pointer;
      font-size: 0.9rem;
    }}
    .btn-secondary:hover {{ background: #60a5fa; }}
    #toast {{
      position: fixed;
      bottom: 80px;
      right: 20px;
      background: #16a34a;
      color: #fff;
      padding: 10px 16px;
      border-radius: 8px;
      font-weight: 600;
      display: none;
      box-shadow: 0 4px 14px rgba(0, 0, 0, 0.25);
      z-index: 100;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>Candidate — Opportunity Review Checklist</h1>
      <p>Tick the boxes for the exact positions/professors you want to apply to. Nothing is emailed until you finalize and send your selection back.</p>
    </header>
    {''.join(sections_html)}
  </div>

  <div id="toast">Copied to clipboard! Paste it straight into chat.</div>

  <div class="action-bar">
    <div class="status-text">Selected to Apply (YES): <span id="selectedCount">0</span> / <strong id="totalCount">0</strong></div>
    <div class="bar-buttons">
      <button type="button" class="btn-secondary" onclick="copyForChat()">📋 Copy Ticked List for Chat</button>
      <button type="button" class="btn-primary" onclick="downloadSelection()">💾 Download Approved File (.json)</button>
    </div>
  </div>

  <script>
    const RECORDS = {json.dumps(all_meta_js)};

    function updateCounts() {{
      const boxes = document.querySelectorAll('.approve-box');
      let checked = 0;
      boxes.forEach(box => {{
        const card = box.closest('.card');
        if (box.checked) {{
          checked++;
          card.classList.add('is-checked');
        }} else {{
          card.classList.remove('is-checked');
        }}
      }});
      document.getElementById('selectedCount').textContent = checked;
      document.getElementById('totalCount').textContent = boxes.length;
    }}

    function setTrackSelection(trackKey, value) {{
      document.querySelectorAll('.card[data-track="' + trackKey + '"] .approve-box').forEach(b => {{
        b.checked = value;
      }});
      updateCounts();
    }}

    function collectDecisions() {{
      const approved = [];
      const rejected = [];
      document.querySelectorAll('.approve-box').forEach(box => {{
        const id = parseInt(box.value, 10);
        if (box.checked) approved.push(id);
        else rejected.push(id);
      }});
      return {{ approved_ids: approved, rejected_ids: rejected }};
    }}

    function showToast(msg) {{
      const t = document.getElementById('toast');
      t.textContent = msg;
      t.style.display = 'block';
      setTimeout(() => {{ t.style.display = 'none'; }}, 3200);
    }}

    function copyForChat() {{
      const dec = collectDecisions();
      const byId = Object.fromEntries(RECORDS.map(r => [r.id, r]));
      const lines = ['FINALIZED APPROVALS FROM TICKBOX CHECKLIST:'];
      lines.push('APPROVED (YES) IDs: ' + JSON.stringify(dec.approved_ids));
      dec.approved_ids.forEach(id => {{
        const r = byId[id];
        if (r) lines.push('- [x] ID ' + id + ' | ' + r.organization + ' — ' + r.role + ' (' + r.contact_email + ')');
      }});
      lines.push('REJECTED (NO) IDs: ' + JSON.stringify(dec.rejected_ids));
      navigator.clipboard.writeText(lines.join('\\n')).then(() => {{
        showToast('Copied ' + dec.approved_ids.length + ' approved items! Press Ctrl+V in chat.');
      }}).catch(() => {{
        prompt('Copy this text and paste into chat:', lines.join('\\n'));
      }});
    }}

    function downloadSelection() {{
      const dec = collectDecisions();
      const payload = {{
        generated_at: new Date().toISOString(),
        approved_ids: dec.approved_ids,
        rejected_ids: dec.rejected_ids
      }};
      const blob = new Blob([JSON.stringify(payload, null, 2)], {{ type: 'application/json' }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'approved_selection.json';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      showToast('Downloaded approved_selection.json (' + dec.approved_ids.length + ' approved)!');
    }}

    updateCounts();
  </script>
</body>
</html>
"""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc_html, encoding="utf-8")
    return output_path
