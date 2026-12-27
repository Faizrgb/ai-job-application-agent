"""SQLite storage, strict cross-run deduplication, Excel/CSV exports, and human approval sync."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from src.checklist_exporter import export_html_checklist, export_markdown_checklist
from src.email_verifier import normalize_email
from src.logger import get_logger
from src.models import OpportunityRecord

logger = get_logger("storage")

REVIEW_COLUMNS = [
    "id",
    "approval_status",
    "star_rating",
    "fit_score",
    "open_status",
    "deadline",
    "organization",
    "department_or_lab",
    "role_or_research_area",
    "location",
    "is_north_india",
    "salary_or_stipend",
    "pay_slab_notes",
    "estimated_monthly_inr",
    "net_gate_required",
    "is_high_value_project",
    "contact_name",
    "contact_email",
    "contact_phone_or_address",
    "fit_reason",
    "key_requirements",
    "source_url",
    "source_name",
    "status",
]

AUDIT_COLUMNS = REVIEW_COLUMNS + [
    "track",
    "source_type",
    "email_subject",
    "draft_file",
    "error_message",
    "discovered_at",
    "updated_at",
    "sent_at",
]

TRACK_SHEET_MAP = {
    "private_job": "Private_Jobs",
    "govt_project": "Govt_Academic_Projects",
    "faculty_pi": "Faculty_PI_Outreach",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dedupe_key(organization: str, role_or_research: str) -> str:
    """Create a normalized deduplication key for organization + role/research topic."""
    org_clean = re.sub(r"[^a-z0-9]+", " ", (organization or "").lower()).strip()
    role_clean = re.sub(r"[^a-z0-9]+", " ", (role_or_research or "").lower()).strip()
    return f"{org_clean}::{role_clean}"


class ApplicationStore:
    """SQLite-backed store managing deduplication, review sheets, approvals, and send caps."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS opportunities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedupe_key TEXT NOT NULL,
                    track TEXT NOT NULL,
                    organization TEXT NOT NULL,
                    department_or_lab TEXT DEFAULT '',
                    role_or_research_area TEXT NOT NULL,
                    contact_name TEXT DEFAULT '',
                    contact_email TEXT DEFAULT '',
                    contact_phone_or_address TEXT DEFAULT '',
                    location TEXT DEFAULT '',
                    is_north_india INTEGER DEFAULT 0,
                    salary_or_stipend TEXT DEFAULT 'Not disclosed',
                    pay_slab_notes TEXT DEFAULT '',
                    estimated_monthly_inr INTEGER,
                    net_gate_required TEXT DEFAULT 'Not Specified',
                    deadline TEXT DEFAULT '',
                    open_status TEXT DEFAULT 'Uncertain',
                    is_high_value_project INTEGER DEFAULT 0,
                    fit_score INTEGER DEFAULT 0,
                    star_rating REAL DEFAULT 0.0,
                    fit_reason TEXT DEFAULT '',
                    key_requirements TEXT DEFAULT '',
                    source_name TEXT DEFAULT '',
                    source_type TEXT DEFAULT '',
                    source_url TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approval_status TEXT DEFAULT 'PENDING',
                    email_subject TEXT DEFAULT '',
                    email_body TEXT DEFAULT '',
                    draft_file TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    discovered_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_opp_dedupe ON opportunities(dedupe_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_opp_url ON opportunities(source_url)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_opp_email ON opportunities(contact_email)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status, approval_status)"
            )
            # Safe forward migration for existing DBs
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(opportunities)").fetchall()
            }
            if "pay_slab_notes" not in existing_cols:
                conn.execute("ALTER TABLE opportunities ADD COLUMN pay_slab_notes TEXT DEFAULT ''")
            if "star_rating" not in existing_cols:
                conn.execute("ALTER TABLE opportunities ADD COLUMN star_rating REAL DEFAULT 0.0")

    def url_exists(self, source_url: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM opportunities WHERE source_url = ? LIMIT 1",
                (source_url.strip(),),
            ).fetchone()
            return row is not None

    def is_duplicate(self, dedupe_key: str, source_url: str, contact_email: str) -> tuple[bool, str]:
        """
        Check strict deduplication rules across all historical runs:
        1. Same source URL
        2. Same normalized organization + role
        3. Same recipient contact email already shortlisted/drafted/sent (never email same address twice)
        """
        norm_email = normalize_email(contact_email)
        with self._connect() as conn:
            row_url = conn.execute(
                "SELECT id FROM opportunities WHERE source_url = ? LIMIT 1",
                (source_url.strip(),),
            ).fetchone()
            if row_url:
                return True, f"Duplicate source URL (existing id={row_url['id']})"

            row_key = conn.execute(
                "SELECT id FROM opportunities WHERE dedupe_key = ? LIMIT 1",
                (dedupe_key,),
            ).fetchone()
            if row_key:
                return True, f"Duplicate organization+role (existing id={row_key['id']})"

            if norm_email:
                row_email = conn.execute(
                    """
                    SELECT id, status FROM opportunities
                    WHERE lower(contact_email) = ?
                      AND status IN ('shortlisted', 'drafted', 'sent')
                    LIMIT 1
                    """,
                    (norm_email,),
                ).fetchone()
                if row_email:
                    return (
                        True,
                        f"Duplicate contact email '{norm_email}' (existing id={row_email['id']}, status={row_email['status']})",
                    )
        return False, ""

    def has_already_emailed(self, contact_email: str, dedupe_key: str, exclude_id: int | None = None) -> bool:
        """Final safety check before sending: never email same email OR same org+role twice."""
        norm_email = normalize_email(contact_email)
        with self._connect() as conn:
            params: list[Any] = [norm_email, dedupe_key]
            clause = "WHERE status = 'sent' AND (lower(contact_email) = ? OR dedupe_key = ?)"
            if exclude_id is not None:
                clause += " AND id != ?"
                params.append(exclude_id)
            row = conn.execute(
                f"SELECT id FROM opportunities {clause} LIMIT 1",
                params,
            ).fetchone()
            return row is not None

    def save_opportunity(self, record: OpportunityRecord) -> tuple[int, bool]:
        """Insert a new opportunity, or log as duplicate if it collides. Returns (row_id, inserted_as_fresh)."""
        now = utc_now_iso()
        record.contact_email = normalize_email(record.contact_email)
        if not record.dedupe_key:
            record.dedupe_key = make_dedupe_key(record.organization, record.role_or_research_area)

        is_dup, dup_reason = self.is_duplicate(record.dedupe_key, record.source_url, record.contact_email)
        if is_dup:
            logger.debug("Skipping duplicate: %s (%s)", record.organization, dup_reason)
            return -1, False

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO opportunities (
                    dedupe_key, track, organization, department_or_lab, role_or_research_area,
                    contact_name, contact_email, contact_phone_or_address, location, is_north_india,
                    salary_or_stipend, pay_slab_notes, estimated_monthly_inr, net_gate_required, deadline, open_status,
                    is_high_value_project, fit_score, star_rating, fit_reason, key_requirements,
                    source_name, source_type, source_url, status, approval_status,
                    email_subject, email_body, draft_file, error_message,
                    discovered_at, updated_at, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.dedupe_key,
                    record.track,
                    record.organization,
                    record.department_or_lab,
                    record.role_or_research_area,
                    record.contact_name,
                    record.contact_email,
                    record.contact_phone_or_address,
                    record.location,
                    int(record.is_north_india),
                    record.salary_or_stipend,
                    record.pay_slab_notes,
                    record.estimated_monthly_inr,
                    record.net_gate_required,
                    record.deadline,
                    record.open_status,
                    int(record.is_high_value_project),
                    record.fit_score,
                    record.star_rating,
                    record.fit_reason,
                    record.key_requirements,
                    record.source_name,
                    record.source_type,
                    record.source_url,
                    record.status,
                    record.approval_status,
                    record.email_subject,
                    record.email_body,
                    record.draft_file,
                    record.error_message,
                    record.discovered_at or now,
                    now,
                    record.sent_at,
                ),
            )
            return int(cur.lastrowid), True

    def _row_to_record(self, row: sqlite3.Row) -> OpportunityRecord:
        data = dict(row)
        data["is_north_india"] = bool(data.get("is_north_india"))
        data["is_high_value_project"] = bool(data.get("is_high_value_project"))
        return OpportunityRecord(**data)

    def list_opportunities(
        self,
        *,
        track: str | None = None,
        statuses: list[str] | None = None,
        approval_status: str | None = None,
        limit: int | None = None,
    ) -> list[OpportunityRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if track:
            clauses.append("track = ?")
            params.append(track)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if approval_status:
            clauses.append("approval_status = ?")
            params.append(approval_status)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM opportunities
            {where}
            ORDER BY is_north_india DESC, fit_score DESC, id DESC
        """
        if limit:
            sql += f" LIMIT {int(limit)}"

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_opportunity(self, record_id: int) -> OpportunityRecord | None:
        """Fetch a single OpportunityRecord by primary key ID, or None if not found."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM opportunities WHERE id = ? LIMIT 1", (int(record_id),)).fetchone()
            return self._row_to_record(row) if row else None

    def update_approval(self, record_id: int, approval_status: str) -> bool:
        val = approval_status.strip().upper()
        if val not in {"PENDING", "YES", "NO"}:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE opportunities SET approval_status = ?, updated_at = ? WHERE id = ?",
                (val, utc_now_iso(), record_id),
            )
            return cur.rowcount > 0

    def save_draft(self, record_id: int, subject: str, body: str, draft_file: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE opportunities
                SET email_subject = ?, email_body = ?, draft_file = ?,
                    status = 'drafted', error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (subject, body, draft_file, utc_now_iso(), record_id),
            )

    def mark_sent(self, record_id: int) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE opportunities
                SET status = 'sent', error_message = '', sent_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, record_id),
            )

    def mark_failed(self, record_id: int, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE opportunities
                SET status = 'failed', error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (error_message[:500], utc_now_iso(), record_id),
            )

    def count_sent_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM opportunities WHERE status = 'sent' AND sent_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_summary_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            by_track = dict(
                conn.execute("SELECT track, COUNT(*) FROM opportunities GROUP BY track").fetchall()
            )
            by_status = dict(
                conn.execute("SELECT status, COUNT(*) FROM opportunities GROUP BY status").fetchall()
            )
            by_approval = dict(
                conn.execute(
                    "SELECT approval_status, COUNT(*) FROM opportunities WHERE status IN ('shortlisted', 'drafted', 'sent') GROUP BY approval_status"
                ).fetchall()
            )
            total = conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
        return {
            "total": int(total),
            "by_track": by_track,
            "by_status": by_status,
            "by_approval": by_approval,
            "sent_today": self.count_sent_today(),
        }

    def export_review_files(
        self,
        review_xlsx_path: Path,
        exports_dir: Path,
        audit_csv_path: Path,
    ) -> dict[str, int]:
        """
        Export:
        1. `data/shortlist_for_review.xlsx` with 3 clean separated tabs (`Private_Jobs`,
           `Govt_Academic_Projects`, `Faculty_PI_Outreach`) sorted highest fit_score first.
        2. Separated CSVs in `data/exports/` for each track.
        3. Full master audit log `data/applications_log.csv` including skipped/failed/sent rows.
        """
        exports_dir.mkdir(parents=True, exist_ok=True)
        review_xlsx_path.parent.mkdir(parents=True, exist_ok=True)

        wb = Workbook()
        # Remove default blank sheet
        wb.remove(wb.active)

        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True, size=10)
        yes_fill = PatternFill(start_color="D9EAD3", end_color="D9EAD3", fill_type="solid")
        no_fill = PatternFill(start_color="F4CCCC", end_color="F4CCCC", fill_type="solid")
        pending_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

        counts: dict[str, int] = {}
        records_by_track: dict[str, list[OpportunityRecord]] = {}

        for track_key, sheet_name in TRACK_SHEET_MAP.items():
            records = self.list_opportunities(
                track=track_key,
                statuses=["shortlisted", "drafted", "sent", "failed"],
            )
            records_by_track[track_key] = records
            counts[sheet_name] = len(records)

            ws = wb.create_sheet(title=sheet_name)
            ws.freeze_panes = "A2"
            ws.append(REVIEW_COLUMNS)

            for col_idx in range(1, len(REVIEW_COLUMNS) + 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

            for rec in records:
                row_dict = rec.model_dump()
                ws.append([row_dict.get(col, "") for col in REVIEW_COLUMNS])
                approval_cell = ws.cell(row=ws.max_row, column=2)
                if rec.approval_status == "YES":
                    approval_cell.fill = yes_fill
                elif rec.approval_status == "NO":
                    approval_cell.fill = no_fill
                else:
                    approval_cell.fill = pending_fill

            ws.auto_filter.ref = f"A1:{get_column_letter(len(REVIEW_COLUMNS))}{max(ws.max_row, 1)}"

            # Clean readable column widths
            width_overrides = {
                "id": 7,
                "approval_status": 16,
                "fit_score": 10,
                "open_status": 13,
                "deadline": 13,
                "organization": 28,
                "department_or_lab": 24,
                "role_or_research_area": 32,
                "location": 22,
                "is_north_india": 14,
                "salary_or_stipend": 22,
                "estimated_monthly_inr": 18,
                "net_gate_required": 16,
                "is_high_value_project": 18,
                "contact_name": 22,
                "contact_email": 30,
                "contact_phone_or_address": 28,
                "fit_reason": 42,
                "key_requirements": 38,
                "source_url": 40,
                "source_name": 24,
                "status": 14,
            }
            for col_idx, col_name in enumerate(REVIEW_COLUMNS, start=1):
                ws.column_dimensions[get_column_letter(col_idx)].width = width_overrides.get(col_name, 18)

            # Separated track CSV
            track_csv = exports_dir / f"{sheet_name.lower()}.csv"
            with track_csv.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.DictWriter(fh, fieldnames=REVIEW_COLUMNS)
                writer.writeheader()
                for rec in records:
                    row_dict = rec.model_dump()
                    writer.writerow({k: row_dict.get(k, "") for k in REVIEW_COLUMNS})

        wb.save(review_xlsx_path)

        # Also export interactive HTML tickbox checklist + Markdown tickbox checklist
        export_html_checklist(records_by_track, review_xlsx_path.parent / "review_checklist.html")
        export_markdown_checklist(records_by_track, review_xlsx_path.parent / "review_checklist.md")

        # Full audit log CSV (every discovered/skipped/shortlisted/drafted/sent row)
        all_records = self.list_opportunities()
        with audit_csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=AUDIT_COLUMNS)
            writer.writeheader()
            for rec in all_records:
                row_dict = rec.model_dump()
                writer.writerow({k: row_dict.get(k, "") for k in AUDIT_COLUMNS})

        return counts

    def sync_approvals_from_xlsx(self, review_xlsx_path: Path) -> dict[str, int]:
        """Read user's YES/NO decisions from `shortlist_for_review.xlsx` back into SQLite."""
        if not review_xlsx_path.exists():
            raise FileNotFoundError(f"Review workbook not found: {review_xlsx_path}")

        wb = load_workbook(review_xlsx_path, data_only=True)
        updated = {"YES": 0, "NO": 0, "PENDING": 0}

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows = list(ws.iter_rows(values_only=True))
            if len(rows) < 2:
                continue
            headers = [str(h).strip() if h is not None else "" for h in rows[0]]
            if "id" not in headers or "approval_status" not in headers:
                continue
            id_idx = headers.index("id")
            app_idx = headers.index("approval_status")

            for row in rows[1:]:
                raw_id = row[id_idx]
                raw_app = row[app_idx]
                if raw_id is None or raw_app is None:
                    continue
                try:
                    rec_id = int(raw_id)
                except (ValueError, TypeError):
                    continue
                val = str(raw_app).strip().upper()
                if val in {"YES", "Y", "APPROVE", "APPROVED"}:
                    val = "YES"
                elif val in {"NO", "N", "REJECT", "REJECTED", "SKIP"}:
                    val = "NO"
                elif val == "PENDING":
                    val = "PENDING"
                else:
                    continue

                if self.update_approval(rec_id, val):
                    updated[val] += 1

        return updated

    def sync_approvals_from_json(self, json_path: Path) -> dict[str, int]:
        """Import approvals downloaded from `review_checklist.html` (`approved_selection.json`)."""
        if not json_path.exists():
            raise FileNotFoundError(f"Selection JSON not found: {json_path}")
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        updated = {"YES": 0, "NO": 0, "PENDING": 0}
        for rec_id in payload.get("approved_ids", []):
            if self.update_approval(int(rec_id), "YES"):
                updated["YES"] += 1
        for rec_id in payload.get("rejected_ids", []):
            if self.update_approval(int(rec_id), "NO"):
                updated["NO"] += 1
        return updated

    def sync_approvals_from_markdown(self, md_path: Path) -> dict[str, int]:
        """Import ticked `- [x] **ID 7**` / `- [ ] **ID 9**` checkboxes from `review_checklist.md`."""
        if not md_path.exists():
            raise FileNotFoundError(f"Markdown checklist not found: {md_path}")
        updated = {"YES": 0, "NO": 0, "PENDING": 0}
        pattern = re.compile(r"^\s*-\s*\[([ xX])\]\s*(?:\*\*)?ID\s*#?(\d+)", re.MULTILINE)
        for tick, id_str in pattern.findall(md_path.read_text(encoding="utf-8")):
            val = "YES" if tick.lower() == "x" else "NO"
            if self.update_approval(int(id_str), val):
                updated[val] += 1
        return updated
