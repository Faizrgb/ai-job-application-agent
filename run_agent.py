"""Main CLI entry point for the two-stage Approve-Before-Send Job Application Agent."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys

from src.config import load_settings
from src.cv_parser import parse_cv
from src.discovery import run_discovery
from src.drafter import OutreachDrafter
from src.extractor import OpportunityExtractor
from src.logger import get_logger, setup_logging
from src.mailer import SafeGmailMailer
from src.storage import ApplicationStore


def cmd_discover(args: argparse.Namespace) -> int:
    settings = load_settings()
    setup_logging(settings.logs_dir, settings.log_level)
    logger = get_logger("cli.discover")

    cv_profile = parse_cv(settings.cv_path, settings.cv_cache_path)
    store = ApplicationStore(settings.db_path)

    existing_urls = {r.source_url for r in store.list_opportunities()}
    logger.info(
        "Starting Stage 1 Discovery (tracks=%s, target=%d, existing_db=%d, llm=%s)",
        args.tracks,
        args.max_leads or settings.target_discovery_count,
        len(existing_urls),
        "OFF (--no-llm)" if args.no_llm else ("ON" if settings.has_gemini_key else "HEURISTIC (no API key)"),
    )

    raw_leads = run_discovery(
        settings,
        tracks=args.tracks,
        max_leads=args.max_leads,
        existing_urls=existing_urls,
    )

    extractor = OpportunityExtractor(settings, cv_profile, use_llm=(not args.no_llm))
    counters = {
        "shortlisted": 0,
        "skipped_no_email": 0,
        "skipped_low_pay": 0,
        "skipped_net_mandatory": 0,
        "skipped_expired": 0,
        "skipped_irrelevant": 0,
        "duplicate": 0,
    }

    # Evaluate sequentially to cleanly respect Gemini free-tier 15 RPM quota without 429 spikes
    for idx, lead in enumerate(raw_leads, start=1):
        logger.info("[%d/%d] Evaluating: %s (%s)", idx, len(raw_leads), lead.title[:75], lead.source_type)
        try:
            record = extractor.process_lead(lead)
            _, inserted = store.save_opportunity(record)
            if not inserted:
                counters["duplicate"] += 1
            else:
                counters[record.status] = counters.get(record.status, 0) + 1
        except Exception as exc:
            logger.error("Error processing lead %s: %s", lead.source_url, exc)

    sheet_counts = store.export_review_files(
        settings.review_xlsx_path,
        settings.exports_dir,
        settings.audit_csv_path,
    )

    print("\n================ DISCOVERY SUMMARY ================")
    for key, val in counters.items():
        print(f"  {key:<24}: {val}")
    print("\n============= SEPARATED REVIEW SHEETS =============")
    for sheet, cnt in sheet_counts.items():
        print(f"  {sheet:<24}: {cnt} rows")
    print(f"\nReview Workbook : {settings.review_xlsx_path}")
    print(f"Track CSVs      : {settings.exports_dir}")
    print(f"Full Audit Log  : {settings.audit_csv_path}")
    print("\nNext step: Open shortlist_for_review.xlsx, change `approval_status` from PENDING -> YES")
    print("for the exact positions you confirm, save it, then run: python run_agent.py sync-approvals")
    return 0


def cmd_sync_approvals(args: argparse.Namespace) -> int:
    settings = load_settings()
    setup_logging(settings.logs_dir, settings.log_level)
    store = ApplicationStore(settings.db_path)

    source_file = args.file
    if source_file:
        from pathlib import Path

        path = Path(source_file)
        ext = path.suffix.lower()
        if ext == ".json":
            updated = store.sync_approvals_from_json(path)
        elif ext in {".md", ".txt"}:
            updated = store.sync_approvals_from_markdown(path)
        else:
            updated = store.sync_approvals_from_xlsx(path)
    else:
        updated = store.sync_approvals_from_xlsx(settings.review_xlsx_path)

    store.export_review_files(settings.review_xlsx_path, settings.exports_dir, settings.audit_csv_path)

    print("\n============= APPROVAL SYNC COMPLETE =============")
    print(f"  YES (Approved) : {updated['YES']}")
    print(f"  NO  (Rejected) : {updated['NO']}")
    print(f"  PENDING        : {updated['PENDING']}")
    print("\nNext step: Run `python run_agent.py draft` to generate tailored emails ONLY for YES rows.")
    return 0


def cmd_draft(args: argparse.Namespace) -> int:
    settings = load_settings()
    setup_logging(settings.logs_dir, settings.log_level)
    logger = get_logger("cli.draft")

    cv_profile = parse_cv(settings.cv_path, settings.cv_cache_path)
    store = ApplicationStore(settings.db_path)

    approved = store.list_opportunities(
        statuses=["shortlisted"],
        approval_status="YES",
        limit=args.limit,
    )
    if not approved:
        print("No shortlisted records marked approval_status='YES' found.")
        print("Open data/shortlist_for_review.xlsx, set YES on rows you want, save, and run `sync-approvals` first.")
        return 0

    drafter = OutreachDrafter(settings, cv_profile)
    drafted_count = 0
    for opp in approved:
        assert opp.id is not None
        logger.info("Drafting email for id=%d (%s — %s)", opp.id, opp.organization, opp.role_or_research_area)
        draft, draft_path = drafter.draft_email(opp)
        store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))
        drafted_count += 1

    store.export_review_files(settings.review_xlsx_path, settings.exports_dir, settings.audit_csv_path)
    print(f"\nDrafted {drafted_count} tailored emails for your approved positions.")
    print(f"Inspect all drafts in: {settings.drafts_dir}")
    print("\nNext step: Review the files in data/drafts/. Test with `python run_agent.py send` (dry-run).")
    print("Only when 100% ready, set DRY_RUN=False in .env and run `python run_agent.py send --live`.")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    settings = load_settings()
    setup_logging(settings.logs_dir, settings.log_level)
    store = ApplicationStore(settings.db_path)

    mailer = SafeGmailMailer(settings, store)
    summary = mailer.send_approved_drafts(live=args.live, limit=args.limit)
    store.export_review_files(settings.review_xlsx_path, settings.exports_dir, settings.audit_csv_path)

    print("\n================= SEND SUMMARY ==================")
    for key, val in summary.items():
        print(f"  {key:<22}: {val}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = ApplicationStore(settings.db_path)
    stats = store.get_summary_stats()

    print("\n================ AGENT STATUS ===================")
    print(f"  Mode (DRY_RUN)   : {settings.dry_run}")
    print(f"  Gemini API Key   : {'Configured' if settings.has_gemini_key else 'NOT SET (heuristic mode)'}")
    print(f"  Gmail SMTP Creds : {'Configured' if settings.has_gmail_credentials else 'NOT SET'}")
    print(f"  CV Attachment    : {settings.cv_path.name} ({'OK' if settings.cv_path.exists() else 'MISSING'})")
    print(f"  Total DB Records : {stats['total']}")
    print(f"  Sent Today       : {stats['sent_today']} / {settings.daily_send_limit}")
    print(f"  By Track         : {stats['by_track']}")
    print(f"  By Status        : {stats['by_status']}")
    print(f"  By Approval      : {stats['by_approval']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local $0-cost Bioinformatics & Life-Sciences Job Application Agent (Approve-Before-Send)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Stage 1: Discover 100-150+ leads, verify emails, score & export shortlist")
    p_disc.add_argument(
        "--tracks",
        choices=["all", "academic", "private", "projects", "faculty"],
        default="all",
        help="Which tracks to discover: academic (Part 1: projects+faculty), private (Part 2), projects, faculty, or all",
    )
    p_disc.add_argument("--max-leads", type=int, default=None, help="Override TARGET_DISCOVERY_COUNT")
    p_disc.add_argument("--no-llm", action="store_true", help="Run deterministic heuristic extraction without Gemini calls")
    p_disc.set_defaults(func=cmd_discover)

    p_sync = sub.add_parser("sync-approvals", help="Stage 2: Import your YES/NO selections from Excel, HTML JSON export, or Markdown checklist")
    p_sync.add_argument("--file", default=None, help="Path to approved_selection.json, review_checklist.md, or .xlsx (defaults to shortlist_for_review.xlsx)")
    p_sync.set_defaults(func=cmd_sync_approvals)

    p_draft = sub.add_parser("draft", help="Stage 3: Draft tailored emails ONLY for YES-approved positions")
    p_draft.add_argument("--limit", type=int, default=20, help="Max approved leads to draft in one run")
    p_draft.set_defaults(func=cmd_draft)

    p_send = sub.add_parser("send", help="Stage 4: Dry-run or live-send ONLY approved drafted emails")
    p_send.add_argument("--live", action="store_true", help="Actually transmit via Gmail SMTP (also requires DRY_RUN=False in .env)")
    p_send.add_argument("--limit", type=int, default=None, help="Max emails to send in this run")
    p_send.set_defaults(func=cmd_send)

    p_stat = sub.add_parser("status", help="Show local database counts, daily quota usage, and config status")
    p_stat.set_defaults(func=cmd_status)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
