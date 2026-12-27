"""Official Google OAuth 2.0 ('Continue with Google') + Gmail REST API sender over HTTPS Port 443.

Why this is the cleanest, most trustworthy architecture:
- Users NEVER type any password or 16-char App Password into OutreachOS — they sign in on accounts.google.com.
- Uses ONLY the Sensitive scope `gmail.send` (+ openid email profile), NOT Restricted scopes — $0 Google verification (no CASA audit).
- Sends raw RFC822 MIME emails (including unaltered PDF CV bytes) strictly over HTTPS Port 443, so it works on Render Free Tier with ZERO SMTP port blocks.
"""

from __future__ import annotations

import base64
import time
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlencode

import httpx

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

# Sensitive scope only (gmail.send) — zero CASA fee, works over HTTPS 443!
OAUTH_SCOPES = "openid email profile https://www.googleapis.com/auth/gmail.send"


def build_google_auth_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": client_id.strip(),
        "redirect_uri": redirect_uri.strip(),
        "response_type": "code",
        "scope": OAUTH_SCOPES,
        "access_type": "offline",
        "prompt": "consent select_account",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_code_for_tokens(
    *,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> dict[str, Any]:
    with httpx.Client(timeout=15.0) as cli:
        resp = cli.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "redirect_uri": redirect_uri.strip(),
                "grant_type": "authorization_code",
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google token exchange failed ({resp.status_code}): {resp.text[:200]}")
        tokens = resp.json()
        tokens["expires_at"] = time.time() + int(tokens.get("expires_in", 3500)) - 60

        ui = cli.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        profile = ui.json() if ui.status_code == 200 else {}
        return {
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token", ""),
            "expires_at": tokens["expires_at"],
            "email": profile.get("email", ""),
            "name": profile.get("name", ""),
            "picture": profile.get("picture", ""),
        }


def refresh_access_token(
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str,
) -> tuple[str, float]:
    with httpx.Client(timeout=15.0) as cli:
        resp = cli.post(
            GOOGLE_TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google token refresh failed ({resp.status_code}): {resp.text[:180]}")
        data = resp.json()
        return data["access_token"], time.time() + int(data.get("expires_in", 3500)) - 60


def send_via_gmail_api(
    *,
    access_token: str,
    msg: EmailMessage,
) -> dict[str, Any]:
    """Transmit a full RFC822 EmailMessage (with unaltered PDF attachment) over HTTPS Port 443 via Gmail REST API."""
    raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    with httpx.Client(timeout=25.0) as cli:
        resp = cli.post(
            GMAIL_SEND_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={"raw": raw_b64},
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Gmail API error ({resp.status_code}): {resp.text[:220]}")
    return resp.json()
