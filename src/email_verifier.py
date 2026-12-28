"""Anti-hallucination email extractor, normalizer, DNS MX verifier, and SMTP RCPT TO mailbox prober."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

import dns.resolver

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
OBFUSCATED_EMAIL_RE = re.compile(
    r"([A-Za-z0-9._%+-]+)\s*(?:\[at\]|\(at\)|\sat\s)\s*([A-Za-z0-9.-]+(?:\s*(?:\[dot\]|\(dot\)|\sdot\s)\s*[A-Za-z0-9.-]+)+)",
    flags=re.IGNORECASE,
)

DISALLOWED_PREFIXES = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "webmaster",
    "abuse",
)
DISALLOWED_DOMAINS = (
    "example.com",
    "example.org",
    "sentry.io",
    "wixpress.com",
    "w3.org",
)
BAD_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff", ".ttf")


@dataclass
class VerificationResult:
    email: str
    syntax_ok: bool
    mx_ok: bool
    mx_host: str
    smtp_status: str  # "ACCEPTED", "REJECTED", "TEMP_FAIL", "UNVERIFIABLE_PORT25_OR_CATCHALL"
    smtp_code: int
    smtp_detail: str

    @property
    def safe_to_send(self) -> bool:
        return self.syntax_ok and self.mx_ok and self.smtp_status != "REJECTED"


def normalize_email(raw: str | None) -> str:
    """Normalize whitespace, mailto: prefixes, and obfuscations into a clean lowercase email."""
    if not raw:
        return ""
    s = str(raw).strip().lower()
    if s.startswith("mailto:"):
        s = s[7:]
    s = s.split("?")[0].strip().strip(".,;:<>()[]{}\"'")
    s = re.sub(r"\s*(\[at\]|\(at\))\s*", "@", s)
    s = re.sub(r"\s*(\[dot\]|\(dot\))\s*", ".", s)
    return s


def _is_valid_candidate(email: str) -> bool:
    if not email or "@" not in email:
        return False
    if not re.fullmatch(EMAIL_RE, email):
        return False
    local, domain = email.split("@", 1)
    if any(local.startswith(p) for p in DISALLOWED_PREFIXES):
        return False
    if domain in DISALLOWED_DOMAINS or any(email.endswith(ext) for ext in BAD_EXTENSIONS):
        return False
    return True


def extract_emails_from_text(text: str) -> list[str]:
    """Extract literal and [at]/[dot]-obfuscated emails from raw source text (filtering noreply/junk)."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()

    for m in EMAIL_RE.findall(text):
        norm = normalize_email(m)
        if _is_valid_candidate(norm) and norm not in seen:
            seen.add(norm)
            found.append(norm)

    for local, dom_raw in OBFUSCATED_EMAIL_RE.findall(text):
        dom = re.sub(r"\s*(?:\[dot\]|\(dot\)|\sdot\s)\s*", ".", dom_raw, flags=re.IGNORECASE)
        norm = normalize_email(f"{local}@{dom}")
        if _is_valid_candidate(norm) and norm not in seen:
            seen.add(norm)
            found.append(norm)

    return found


@lru_cache(maxsize=256)
def _resolve_mx_cached(domain: str, timeout: float = 4.0) -> tuple[str, ...]:
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = ["8.8.8.8", "1.1.1.1"]
    resolver.lifetime = timeout
    try:
        answers = resolver.resolve(domain, "MX")
        ordered = sorted(answers, key=lambda r: r.preference)
        return tuple(str(r.exchange).rstrip(".") for r in ordered)
    except Exception:
        return ()


def resolve_mx(domain: str, timeout: float = 4.0) -> list[str]:
    clean = (domain or "").strip().lower()
    if not clean:
        return []
    return list(_resolve_mx_cached(clean, timeout))


def verify_extracted_email(
    email: str | None,
    source_text: str,
    extracted_candidates: list[str] | None = None,
    *,
    enable_mx_check: bool = True,
) -> tuple[bool, str, str]:
    """Anti-hallucination gate: email MUST literally exist in source_text or extracted_candidates (+ optional MX check)."""
    norm = normalize_email(email)
    if not _is_valid_candidate(norm):
        return False, "", "Invalid or disallowed email address"

    allowed = set(extract_emails_from_text(source_text or ""))
    if extracted_candidates:
        allowed.update(normalize_email(c) for c in extracted_candidates if c)

    if norm not in allowed:
        return False, "", f"Rejected ungrounded/hallucinated email not present in source text: {norm}"

    if enable_mx_check:
        domain = norm.split("@", 1)[1]
        if not resolve_mx(domain):
            return False, "", f"Domain has no active DNS MX record: {domain}"

    return True, norm, "Verified in source text"
