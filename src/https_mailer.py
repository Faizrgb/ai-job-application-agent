"""Zero-cost HTTPS (Port 443) Gmail Relay via the user's own Google Apps Script Web App.

Why this exists:
Cloud free tiers like Render block outbound SMTP/IMAP ports (25, 465, 587, 993) to prevent abuse.
By deploying a tiny 35-line script on the user's OWN Google Apps Script account (script.google.com),
OutreachOS sends emails with unaltered PDF attachments AND audits Gmail bounces/replies strictly over
HTTPS Port 443 — 100% free, zero credit card, directly from the user's own Gmail account!
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx


def send_via_apps_script_relay(
    *,
    relay_url: str,
    relay_secret: str,
    to_email: str,
    subject: str,
    body: str,
    sender_name: str = "",
    cv_path: Path | None = None,
) -> dict[str, Any]:
    """POST an email + optional unaltered PDF attachment to the user's Apps Script Web App over HTTPS 443."""
    url = relay_url.strip()
    if not url.startswith("https://script.google.com/"):
        raise ValueError("Relay URL must be a valid https://script.google.com/macros/s/.../exec URL.")

    payload: dict[str, Any] = {
        "action": "send",
        "secret": relay_secret.strip(),
        "to": to_email.strip(),
        "subject": subject,
        "body": body,
        "senderName": sender_name.strip(),
    }

    if cv_path is not None and cv_path.exists():
        raw_bytes = cv_path.read_bytes()
        payload["attachmentName"] = cv_path.name
        payload["attachmentBase64"] = base64.b64encode(raw_bytes).decode("ascii")

    with httpx.Client(timeout=30.0, follow_redirects=True) as cli:
        resp = cli.post(url, json=payload)

    if resp.status_code >= 400:
        raise RuntimeError(f"Relay HTTP {resp.status_code}: {resp.text[:200]}")

    try:
        data = resp.json()
    except Exception:
        raise RuntimeError(
            "Apps Script returned HTML instead of JSON — make sure Web App access is set to 'Anyone' and you used the /exec URL."
        )

    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "Apps Script relay rejected the request (check Secret Token).")
    return data


def audit_via_apps_script_relay(
    *,
    relay_url: str,
    relay_secret: str,
    sent_emails: list[str],
    days_back: int = 14,
) -> dict[str, Any]:
    """Query Gmail bounces and recent HR replies over HTTPS 443 via the user's Apps Script Web App."""
    url = relay_url.strip()
    if not url.startswith("https://script.google.com/"):
        raise ValueError("Relay URL must be a valid https://script.google.com/macros/s/.../exec URL.")

    payload = {
        "action": "audit",
        "secret": relay_secret.strip(),
        "daysBack": max(1, min(int(days_back), 30)),
        "sentEmails": [e.strip().lower() for e in sent_emails if e],
    }

    with httpx.Client(timeout=30.0, follow_redirects=True) as cli:
        resp = cli.post(url, json=payload)

    if resp.status_code >= 400:
        raise RuntimeError(f"Relay HTTP {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "Apps Script audit failed (check Secret Token).")
    return data
