"""Read-only Gmail IMAP audit scanner for delivery bounces and HR/recruiter replies."""

from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from typing import Any

from src.storage import ApplicationStore


def _decode_hdr(val: str | None) -> str:
    if not val:
        return ""
    out: list[str] = []
    for txt, enc in decode_header(val):
        if isinstance(txt, bytes):
            out.append(txt.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(txt))
    return "".join(out)


def _extract_plain(msg: email.message.Message) -> str:
    parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "message/delivery-status"):
                raw = part.get_payload(decode=True)
                if raw:
                    parts.append(raw.decode(part.get_content_charset() or "utf-8", errors="replace"))
    else:
        raw = msg.get_payload(decode=True)
        if raw:
            parts.append(raw.decode(msg.get_content_charset() or "utf-8", errors="replace"))
    return "\n".join(parts)


def audit_gmail_inbox(
    *,
    gmail_address: str,
    gmail_app_password: str,
    store: ApplicationStore | None = None,
    sent_emails: list[dict[str, str]] | None = None,
    days_back: int = 14,
) -> dict[str, Any]:
    """Scan Gmail All Mail / Spam / Trash in strictly READ-ONLY mode for bounces and replies (fast partial-fetch)."""
    if not gmail_address or not gmail_app_password:
        raise ValueError("Gmail address and Gmail App Password are required to run Gmail audit.")

    sent_by_email: dict[str, dict[str, Any]] = {}
    if store is not None:
        for r in store.list_opportunities(statuses=["sent"]):
            if r.contact_email:
                sent_by_email[r.contact_email.strip().lower()] = {
                    "id": r.id,
                    "organization": r.organization,
                }
    if sent_emails:
        for item in sent_emails:
            em = str(item.get("email", "")).strip().lower()
            if em:
                sent_by_email[em] = {
                    "id": item.get("id"),
                    "organization": item.get("organization") or em,
                }

    sent_domains = {
        em.split("@")[-1] for em in sent_by_email if "@" in em and not em.endswith("gmail.com")
    }

    since_str = (datetime.now(timezone.utc) - timedelta(days=max(1, days_back))).strftime("%d-%b-%Y")
    bounces: dict[str, dict[str, Any]] = {}
    replies: list[dict[str, Any]] = []

    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=18)
    try:
        imap.login(gmail_address.strip(), gmail_app_password.replace(" ", "").strip())
        for folder in ('"[Gmail]/All Mail"', '"[Gmail]/Spam"', '"[Gmail]/Trash"'):
            st_sel, _ = imap.select(folder, readonly=True)
            if st_sel != "OK":
                continue
            criteria = f'(SINCE "{since_str}" NOT FROM "{gmail_address.strip()}")'
            st_srch, data = imap.search(None, criteria)
            if st_srch != "OK" or not data or not data[0]:
                continue
            mids = data[0].split()[-40:]  # fast recent cap
            if not mids:
                continue
            # Batch fetch headers + first 2048 bytes of body in ONE round-trip (5-8x faster than per-message RFC822!)
            id_set = b",".join(mids)
            st_f, mdata = imap.fetch(id_set, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)] BODY.PEEK[TEXT]<0.2048>)")
            if st_f != "OK" or not mdata:
                continue

            # Group pairs returned by IMAP batch fetch
            cur_hdr = b""
            cur_txt = b""
            entries: list[tuple[bytes, bytes]] = []
            for item in mdata:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                meta = item[0].upper() if isinstance(item[0], bytes) else b""
                payload = item[1] if isinstance(item[1], bytes) else b""
                if b"HEADER.FIELDS" in meta:
                    if cur_hdr or cur_txt:
                        entries.append((cur_hdr, cur_txt))
                    cur_hdr, cur_txt = payload, b""
                elif b"TEXT" in meta:
                    cur_txt = payload
            if cur_hdr or cur_txt:
                entries.append((cur_hdr, cur_txt))

            for raw_hdr, raw_txt in entries:
                msg = email.message_from_bytes(raw_hdr)
                frm = _decode_hdr(msg.get("From", ""))
                subj = _decode_hdr(msg.get("Subject", ""))
                dt = _decode_hdr(msg.get("Date", ""))
                low_f, low_s = frm.lower(), subj.lower()
                if gmail_address.strip().lower() in low_f:
                    continue

                body = raw_txt.decode("utf-8", errors="replace")
                is_bounce = any(
                    k in low_f for k in ("mailer-daemon", "postmaster", "mail delivery")
                ) or any(
                    k in low_s
                    for k in (
                        "delivery status notification",
                        "undeliverable",
                        "undelivered",
                        "mail delivery failed",
                        "returned mail",
                        "failure notice",
                    )
                )
                if is_bounce:
                    body_low = body.lower()
                    hits = [em for em in sent_by_email if em in body_low or em in low_s]
                    m_diag = re.search(
                        r"(550[^\r\n]*|554[^\r\n]*|Address not found[^\r\n]*|Message blocked[^\r\n]*|Delivery incomplete[^\r\n]*|User unknown[^\r\n]*|Hop count exceeded[^\r\n]*)",
                        body,
                        flags=re.I,
                    )
                    reason = m_diag.group(1).strip()[:160] if m_diag else re.sub(r"\s+", " ", body)[:160]
                    for em in hits or [f"unmatched:{subj[:40]}"]:
                        rec = sent_by_email.get(em)
                        bounces[em] = {
                            "id": rec["id"] if rec else None,
                            "organization": rec["organization"] if rec else "Unknown",
                            "email": em,
                            "date": dt,
                            "reason": reason,
                        }
                else:
                    m_addr = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", frm)
                    sender_em = m_addr.group(1).lower() if m_addr else ""
                    sender_dom = sender_em.split("@")[-1] if "@" in sender_em else ""
                    if (
                        sender_em in sent_by_email
                        or (sender_dom and sender_dom in sent_domains)
                        or any(k in low_s for k in ("application", "interview", "shortlist", "position", "resume"))
                    ):
                        replies.append(
                            {
                                "folder": folder.strip('"'),
                                "date": dt,
                                "from": frm[:100],
                                "subject": subj[:120],
                                "snippet": re.sub(r"\s+", " ", body)[:220],
                            }
                        )
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    return {
        "total_sent_tracked": len(sent_by_email),
        "bounce_count": len(bounces),
        "delivered_cleanly": max(0, len(sent_by_email) - len(bounces)),
        "bounces": list(bounces.values()),
        "replies": replies[:25],
    }
