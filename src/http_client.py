"""Polite HTTP client with retries/backoff, URL blocklisting, HTML cleaning, and PDF circular parsing."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.email_verifier import extract_emails_from_text
from src.logger import get_logger

logger = get_logger("http_client")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class TransientHTTPError(Exception):
    """Raised on 429 or 5xx responses to trigger tenacity retry with backoff."""


@dataclass
class FetchedPage:
    """Cleaned result of fetching an HTML page or PDF circular."""

    url: str
    final_url: str
    status_code: int
    content_type: str
    title: str
    text: str
    emails: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # (absolute_url, anchor_text)


def is_url_blocked(url: str, blocked_domains: list[str]) -> bool:
    """Return True if URL belongs to a blocked job portal or Easy Apply trap."""
    if not url:
        return True
    lower = url.lower().strip()
    if "easy-apply" in lower or "easyapply" in lower:
        return True
    parsed = urlparse(lower)
    host_path = f"{parsed.netloc}{parsed.path}"
    for blocked in blocked_domains:
        token = blocked.lower().strip()
        if not token:
            continue
        if "/" in token:
            if token in host_path:
                return True
        else:
            if parsed.netloc == token or parsed.netloc.endswith("." + token):
                return True
    return False


def _extract_pdf_bytes_text(content: bytes) -> str:
    """Extract clean text from a downloaded PDF recruitment notice/circular."""
    try:
        reader = PdfReader(io.BytesIO(content))
        parts: list[str] = []
        for idx, page in enumerate(reader.pages):
            if idx >= 8:  # Cap very long PDFs to first 8 pages for speed/quota
                break
            parts.append((page.extract_text() or "").strip())
        return "\n\n".join(p for p in parts if p)
    except Exception as exc:
        logger.debug("PDF parse failed: %s", exc)
        return ""


def _parse_html(html: str, base_url: str) -> tuple[str, str, list[str], list[tuple[str, str]]]:
    soup = BeautifulSoup(html, "lxml")

    # Collect mailto links BEFORE stripping tags
    mailto_hrefs: list[str] = []
    links: list[tuple[str, str]] = []
    seen_links: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        anchor_text = " ".join(anchor.get_text(" ", strip=True).split())
        if not href:
            continue
        if href.lower().startswith("mailto:"):
            mailto_hrefs.append(href)
            continue
        if href.startswith(("#", "javascript:", "tel:")):
            continue
        abs_url = urljoin(base_url, href)
        if abs_url.startswith(("http://", "https://")) and abs_url not in seen_links:
            seen_links.add(abs_url)
            links.append((abs_url, anchor_text[:160]))

    title = ""
    if soup.title and soup.title.string:
        title = " ".join(soup.title.string.split())

    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()

    raw_text = soup.get_text(separator="\n")
    lines = [" ".join(line.split()) for line in raw_text.splitlines()]
    clean_text = "\n".join(line for line in lines if line)

    emails = extract_emails_from_text(clean_text, mailto_hrefs=mailto_hrefs)
    return title, clean_text, emails, links


class PoliteHTTPClient:
    """Reusable HTTP client with exponential backoff, SSL fallback for quirky .ac.in/.res.in sites, and caching."""

    def __init__(self, timeout_seconds: int = 20, blocked_domains: list[str] | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self.blocked_domains = blocked_domains or []
        self._cache: dict[str, FetchedPage | None] = {}
        self._client = httpx.Client(
            headers=DEFAULT_HEADERS,
            timeout=httpx.Timeout(min(timeout_seconds, 12.0), connect=5.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PoliteHTTPClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @retry(
        retry=retry_if_exception_type(TransientHTTPError),
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1.5, min=2, max=6),
        reraise=True,
    )
    def _get_with_retry(self, url: str) -> httpx.Response:
        resp = self._client.get(url)
        if resp.status_code in {429, 502, 503, 504}:
            raise TransientHTTPError(f"HTTP {resp.status_code} for {url}")
        return resp

    def fetch_json(self, url: str) -> object | None:
        """Fetch and decode a public JSON endpoint with retries."""
        if is_url_blocked(url, self.blocked_domains):
            return None
        try:
            resp = self._get_with_retry(url)
            if resp.status_code >= 400:
                logger.debug("JSON fetch HTTP %s: %s", resp.status_code, url)
                return None
            return resp.json()
        except Exception as exc:
            logger.warning("JSON fetch failed for %s: %s", url, exc)
            return None

    def fetch_page(self, url: str, allow_pdf: bool = True) -> FetchedPage | None:
        """Fetch an HTML page or PDF circular and return cleaned text, emails, and discovered links."""
        if not url or is_url_blocked(url, self.blocked_domains):
            return None
        if url in self._cache:
            return self._cache[url]
        if len(self._cache) >= 200:
            self._cache.pop(next(iter(self._cache)))

        try:
            resp = self._get_with_retry(url)
        except Exception as exc:
            # Many Indian .ac.in / .res.in websites have misconfigured intermediate SSL certs.
            if "CERTIFICATE_VERIFY_FAILED" in str(exc) or "SSL" in str(exc).upper():
                try:
                    with httpx.Client(
                        headers=DEFAULT_HEADERS,
                        timeout=httpx.Timeout(self.timeout_seconds, connect=10.0),
                        follow_redirects=True,
                        verify=False,
                    ) as fallback_client:
                        resp = fallback_client.get(url)
                except Exception as exc2:
                    logger.debug("Fetch failed even with SSL fallback for %s: %s", url, exc2)
                    self._cache[url] = None
                    return None
            else:
                logger.debug("Fetch failed for %s: %s", url, exc)
                self._cache[url] = None
                return None

        if resp.status_code >= 400:
            logger.debug("HTTP %s for %s", resp.status_code, url)
            self._cache[url] = None
            return None

        content_type = (resp.headers.get("content-type") or "").lower()
        final_url = str(resp.url)

        if "application/pdf" in content_type or final_url.lower().endswith(".pdf"):
            if not allow_pdf:
                self._cache[url] = None
                return None
            pdf_text = _extract_pdf_bytes_text(resp.content)
            emails = extract_emails_from_text(pdf_text)
            title = urlparse(final_url).path.rsplit("/", 1)[-1]
            page = FetchedPage(
                url=url,
                final_url=final_url,
                status_code=resp.status_code,
                content_type="application/pdf",
                title=title,
                text=pdf_text,
                emails=emails,
                links=[],
            )
            self._cache[url] = page
            return page

        if "html" not in content_type and "xml" not in content_type and "text" not in content_type:
            self._cache[url] = None
            return None

        title, clean_text, emails, links = _parse_html(resp.text, final_url)
        page = FetchedPage(
            url=url,
            final_url=final_url,
            status_code=resp.status_code,
            content_type=content_type,
            title=title,
            text=clean_text,
            emails=emails,
            links=links,
        )
        self._cache[url] = page
        return page


def filter_promising_sublinks(
    links: list[tuple[str, str]],
    base_domain: str,
    positive_patterns: list[str],
    max_links: int = 6,
) -> list[tuple[str, str]]:
    """Select the highest-signal sublinks (vacancies, PDFs, faculty profiles, careers) on a site."""
    scored: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    domain_l = base_domain.lower().strip()

    for abs_url, anchor_text in links:
        url_l = abs_url.lower()
        if abs_url in seen:
            continue
        parsed = urlparse(url_l)
        if domain_l and domain_l not in parsed.netloc:
            continue
        # Skip media/archive/login links
        if any(url_l.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".mp4", ".zip", ".css", ".js")):
            continue
        if any(bad in url_l for bad in ("login", "signin", "tender", "rti", "gallery", "photo")):
            continue

        combined = f"{anchor_text.lower()} {parsed.path}"
        score = 0
        for pat in positive_patterns:
            if pat in combined:
                score += 2
        if url_l.endswith(".pdf") and score > 0:
            score += 3  # Direct PDF job circulars frequently contain PI emails & stipends
        if re.search(r"202[567]", combined):
            score += 2  # Recent 2025/2026/2027 notices prioritized
        if score > 0:
            seen.add(abs_url)
            scored.append((score, abs_url, anchor_text))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [(u, t) for _, u, t in scored[:max_links]]
