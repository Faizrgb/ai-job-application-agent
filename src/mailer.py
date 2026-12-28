"""Safe Gmail SMTP_SSL sender with unaltered PDF attachment, daily cap, jitter, and dry-run lock."""

from __future__ import annotations

import email.policy
import random
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.config import Settings
from src.logger import get_logger
from src.models import OpportunityRecord
from src.storage import ApplicationStore

logger = get_logger("mailer")


def _clean_display_name(raw_name: str) -> str:
    """Keep From display name strictly RFC-5322 safe (no newlines, weird symbols, or runaway header text)."""
    cleaned = re.sub(r"[\r\n<>\"\\;:,]+", " ", (raw_name or "").strip())
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 48:
        cleaned = " ".join(cleaned.split()[:4])[:48].strip()
    return cleaned


def build_email_message(
    *,
    sender_name: str,
    sender_email: str,
    recipient_email: str,
    subject: str,
    body: str,
    cv_path: Path | None = None,
    cv_bytes: bytes | None = None,
    cv_filename: str = "CV.pdf",
) -> EmailMessage:
    """Build an RFC-5322 / DKIM-compliant EmailMessage with unaltered CV PDF attached as raw bytes."""
    clean_sender = sender_email.strip()
    clean_recipient = recipient_email.strip()
    clean_name = _clean_display_name(sender_name)
    sender_domain = clean_sender.split("@", 1)[1] if "@" in clean_sender else "gmail.com"

    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = formataddr((clean_name, clean_sender)) if clean_name else clean_sender
    msg["To"] = clean_recipient
    msg["Subject"] = " ".join((subject or "Job Application").splitlines()).strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    msg["Reply-To"] = clean_sender
    msg.set_content(body, subtype="plain", charset="utf-8")

    # Attach exact unaltered bytes of the candidate's CV PDF (in-memory or from disk)
    raw_pdf: bytes | None = None
    attach_name = cv_filename
    if cv_bytes is not None:
        raw_pdf = cv_bytes
    elif cv_path is not None:
        if not cv_path.exists():
            raise FileNotFoundError(f"CV attachment missing: {cv_path}")
        raw_pdf = cv_path.read_bytes()
        attach_name = cv_path.name

    if raw_pdf:
        msg.add_attachment(
            raw_pdf,
            maintype="application",
            subtype="pdf",
            filename=attach_name,
        )
    return msg


def transmit_gmail_smtp(
    *,
    gmail_address: str,
    gmail_app_password: str,
    msg: EmailMessage,
    timeout: int = 20,
) -> None:
    """Transmit one EmailMessage synchronously via Gmail SMTP_SSL (465) with automatic 587 STARTTLS fallback."""
    context = ssl.create_default_context()
    addr = gmail_address.strip()
    pwd = gmail_app_password.replace(" ", "").strip()
    to_hdr = str(msg["To"] or "").strip()
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=timeout, context=context) as server:
            server.login(addr, pwd)
            server.send_message(msg, from_addr=addr, to_addrs=[to_hdr] if to_hdr else None)
    except smtplib.SMTPException:
        # SMTPException subclasses OSError: never fall back / re-login on auth or recipient
        # errors (repeated bad logins can lock the Gmail account).
        raise
    except OSError:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(addr, pwd)
            server.send_message(msg, from_addr=addr, to_addrs=[to_hdr] if to_hdr else None)


class SafeGmailMailer:
    """Sends approved drafted emails via Gmail SMTP_SSL with strict safety guardrails."""

    SMTP_HOST = "smtp.gmail.com"
    SMTP_PORT = 465

    def __init__(self, settings: Settings, store: ApplicationStore) -> None:
        self.settings = settings
        self.store = store

    @retry(
        retry=retry_if_exception(
            lambda e: isinstance(e, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError))
            or (isinstance(e, OSError) and not isinstance(e, smtplib.SMTPException))
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2.0, min=3, max=20),
        reraise=True,
    )
    def _smtp_transmit(self, msg: EmailMessage) -> None:
        transmit_gmail_smtp(
            gmail_address=self.settings.gmail_address,
            gmail_app_password=self.settings.gmail_app_password,
            msg=msg,
            timeout=25,
        )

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

            try:
                msg = build_email_message(
                    sender_name=self.settings.sender_name,
                    sender_email=self.settings.gmail_address or "dryrun@local",
                    recipient_email=opp.contact_email,
                    subject=opp.email_subject,
                    body=opp.email_body,
                    cv_path=self.settings.cv_path,
                )
            except FileNotFoundError as exc:
                # Missing CV must not abort the whole batch.
                logger.error("Skipping id=%d: %s", opp.id, exc)
                summary["failed"] += 1
                continue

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
