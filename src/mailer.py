"""Safe Gmail SMTP_SSL sender with unaltered PDF attachment, daily cap, jitter, and dry-run lock."""

from __future__ import annotations

import random
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.config import Settings
from src.logger import get_logger
from src.models import OpportunityRecord
from src.storage import ApplicationStore

logger = get_logger("mailer")


def build_email_message(
    *,
    sender_name: str,
    sender_email: str,
    recipient_email: str,
    subject: str,
    body: str,
    cv_path: Path,
) -> EmailMessage:
    """Build a plain-text EmailMessage with the unaltered CV PDF attached as raw bytes."""
    if not cv_path.exists():
        raise FileNotFoundError(f"CV attachment missing: {cv_path}")

    msg = EmailMessage()
    msg["From"] = f"{sender_name} <{sender_email}>" if sender_name else sender_email
    msg["To"] = recipient_email
    msg["Subject"] = subject
    msg.set_content(body, subtype="plain", charset="utf-8")

    # Attach exact unaltered bytes of the candidate's CV PDF
    pdf_bytes = cv_path.read_bytes()
    msg.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=cv_path.name,
    )
    return msg


class SafeGmailMailer:
    """Sends approved drafted emails via Gmail SMTP_SSL with strict safety guardrails."""

    SMTP_HOST = "smtp.gmail.com"
    SMTP_PORT = 465

    def __init__(self, settings: Settings, store: ApplicationStore) -> None:
        self.settings = settings
        self.store = store

    @retry(
        retry=retry_if_exception_type((smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError, OSError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2.0, min=3, max=20),
        reraise=True,
    )
    def _smtp_transmit(self, msg: EmailMessage) -> None:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(self.SMTP_HOST, self.SMTP_PORT, timeout=30, context=context) as server:
            server.login(self.settings.gmail_address, self.settings.gmail_app_password)
            server.send_message(msg)

    def send_approved_drafts(self, *, live: bool = False, limit: int | None = None) -> dict[str, int]:
        """
        Send drafted emails ONLY for records with approval_status='YES'.
        Requires BOTH `settings.dry_run == False` AND `live == True` to actually connect to Gmail.
        """
        summary = {"sent": 0, "dry_run_simulated": 0, "skipped_duplicate": 0, "skipped_cap": 0, "failed": 0}
        is_really_live = live and (not self.settings.dry_run)

        if live and self.settings.dry_run:
            logger.warning(
                "Blocked live send because DRY_RUN=True in .env! "
                "Review drafts first, then set DRY_RUN=False in .env and re-run with --live."
            )

        if is_really_live and not self.settings.has_gmail_credentials:
            raise RuntimeError(
                "Gmail credentials missing in .env. Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD before live sending."
            )

        sent_today = self.store.count_sent_today()
        remaining_quota = max(0, self.settings.daily_send_limit - sent_today)
        if remaining_quota <= 0:
            logger.warning(
                "Daily send cap reached (%d/%d sent today). Stopping safely.",
                sent_today,
                self.settings.daily_send_limit,
            )
            return summary

        batch_cap = min(remaining_quota, limit) if limit else remaining_quota
        ready = self.store.list_opportunities(statuses=["drafted"], approval_status="YES", limit=batch_cap)

        if not ready:
            logger.info("No approved ('YES') drafted emails ready to send.")
            return summary

        logger.info(
            "Processing %d approved drafts (mode=%s, sent_today=%d/%d)",
            len(ready),
            "LIVE_SMTP" if is_really_live else "DRY_RUN",
            sent_today,
            self.settings.daily_send_limit,
        )

        for idx, opp in enumerate(ready):
            assert opp.id is not None

            # Final cross-run duplicate safety guard before transmission
            if self.store.has_already_emailed(opp.contact_email, opp.dedupe_key, exclude_id=opp.id):
                logger.warning(
                    "Duplicate protection blocked send for id=%d (%s -> %s)",
                    opp.id,
                    opp.organization,
                    opp.contact_email,
                )
                summary["skipped_duplicate"] += 1
                continue

            if not opp.contact_email or not opp.email_subject or not opp.email_body:
                logger.warning("Skipping id=%d: missing email/subject/body", opp.id)
                summary["failed"] += 1
                continue

            msg = build_email_message(
                sender_name=self.settings.sender_name,
                sender_email=self.settings.gmail_address or "dryrun@local",
                recipient_email=opp.contact_email,
                subject=opp.email_subject,
                body=opp.email_body,
                cv_path=self.settings.cv_path,
            )

            if not is_really_live:
                logger.info(
                    "[DRY-RUN] Would send id=%d | To: %s | Subject: %s | Attachment: %s (%d bytes)",
                    opp.id,
                    opp.contact_email,
                    opp.email_subject,
                    self.settings.cv_path.name,
                    self.settings.cv_path.stat().st_size,
                )
                summary["dry_run_simulated"] += 1
                continue

            try:
                self._smtp_transmit(msg)
                self.store.mark_sent(opp.id)
                summary["sent"] += 1
                logger.info(
                    "[SENT %d/%d] id=%d | To: %s | Org: %s",
                    sent_today + summary["sent"],
                    self.settings.daily_send_limit,
                    opp.id,
                    opp.contact_email,
                    opp.organization,
                )

                # Randomized human-like delay between live sends to protect Gmail reputation
                if idx < len(ready) - 1:
                    low = max(5, self.settings.min_delay_seconds)
                    high = max(low, self.settings.max_delay_seconds)
                    delay = random.uniform(low, high)
                    logger.info("Sleeping %.1f seconds before next send...", delay)
                    time.sleep(delay)

            except Exception as exc:
                logger.error("Failed sending id=%d (%s): %s", opp.id, opp.contact_email, exc)
                self.store.mark_failed(opp.id, str(exc))
                summary["failed"] += 1

        return summary
