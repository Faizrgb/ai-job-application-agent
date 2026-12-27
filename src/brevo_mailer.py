"""Zero-password HTTPS Port 443 email sender via Brevo free REST API (300 emails/day, $0, no credit card).

Why Brevo API Key:
- Users NEVER enter their Gmail password or set up Google Cloud Console.
- Works on Render Free Tier over HTTPS Port 443 (zero SMTP port blocks).
- Attaches the user's unaltered CV PDF as base64 and sets Reply-To to the user's own email.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"


def send_via_brevo_api(
    *,
    api_key: str,
    sender_email: str,
    sender_name: str,
    recipient_email: str,
    subject: str,
    body: str,
    cv_path: Path | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Send a plain-text outreach email + optional unaltered PDF attachment via Brevo HTTPS API."""
    clean_key = api_key.strip()
    clean_sender = sender_email.strip()
    if not clean_key:
        raise ValueError("Missing Brevo API Key.")
    if "@" not in clean_sender:
        raise ValueError("Enter your verified Sender Email address in Setup.")

    payload: dict[str, Any] = {
        "sender": {"name": sender_name.strip() or clean_sender.split("@")[0], "email": clean_sender},
        "replyTo": {"name": sender_name.strip() or clean_sender.split("@")[0], "email": clean_sender},
        "to": [{"email": recipient_email.strip()}],
        "subject": subject,
        "textContent": body,
    }

    if cv_path is not None and cv_path.exists():
        raw_bytes = cv_path.read_bytes()
        payload["attachment"] = [
            {
                "name": cv_path.name,
                "content": base64.b64encode(raw_bytes).decode("ascii"),
            }
        ]

    with httpx.Client(timeout=timeout) as cli:
        resp = cli.post(
            BREVO_API_URL,
            headers={
                "accept": "application/json",
                "api-key": clean_key,
                "content-type": "application/json",
            },
            json=payload,
        )

    if resp.status_code >= 400:
        try:
            err_msg = resp.json().get("message") or resp.text[:220]
        except Exception:
            err_msg = resp.text[:220]
        raise RuntimeError(f"Brevo API error ({resp.status_code}): {err_msg}")

    return resp.json() if resp.content else {"ok": True}
