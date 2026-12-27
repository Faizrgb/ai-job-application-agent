"""Free DuckDuckGo (`ddgs`) deep-web discovery across Academic Projects, Faculty PIs, and Private Labs."""

from __future__ import annotations

import time
from typing import Any

from src.email_verifier import extract_emails_from_text
from src.http_client import PoliteHTTPClient, is_url_blocked
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.web_search")


def _normalize_search_href(href: str) -> str:
    """Resolve relative redirect URLs returned by certain ddgs backends (e.g., Startpage `/go/v1/...`)."""
    raw = (href or "").strip()
    if raw.startswith("/go/"):
        return f"https://www.startpage.com{raw}"
    if raw.startswith("//"):
        return f"https:{raw}"
    return raw


def discover_web_search_leads(
    http: PoliteHTTPClient,
    queries_by_track: dict[str, list[str]],
    *,
    allowed_tracks: set[str] | None = None,
    results_per_query: int = 10,
    max_total: int | None = None,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """
    Run targeted, zero-cost DuckDuckGo queries for open roles & faculty profiles,
    strictly skipping blocked portals (Naukri, Indeed, Easy Apply) and fetching full HTML/PDF pages.
    """
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()

    try:
        from ddgs import DDGS
    except Exception as exc:
        logger.warning("ddgs package unavailable, skipping web search discovery: %s", exc)
        return leads

    # Distribute budget evenly across enabled tracks so small runs cover all 3 tracks
    active_tracks = [t for t in queries_by_track if (not allowed_tracks or t in allowed_tracks)]
    per_track_cap = max(2, (max_total // max(1, len(active_tracks)))) if max_total else None

    with DDGS() as ddgs:
        for track_key in active_tracks:
            if max_total is not None and len(leads) >= max_total:
                break
            queries = queries_by_track.get(track_key, [])
            track_collected = 0

            for query in queries:
                if max_total is not None and len(leads) >= max_total:
                    break
                if per_track_cap is not None and track_collected >= per_track_cap:
                    break
                logger.info("Web search [%s]: %s", track_key, query[:95])
                try:
                    results = list(ddgs.text(query, max_results=results_per_query))
                except Exception as exc:
                    logger.warning("Search query rate-limited/failed (%s): %s", track_key, exc)
                    time.sleep(1.5)
                    continue

                for item in results:
                    if max_total is not None and len(leads) >= max_total:
                        break
                    if per_track_cap is not None and track_collected >= per_track_cap:
                        break
                    href = _normalize_search_href(item.get("href") or "")
                    title = (item.get("title") or "").strip()
                    snippet = (item.get("body") or "").strip()

                    if not href.startswith(("http://", "https://")) or href in visited or is_url_blocked(href, http.blocked_domains):
                        continue

                    visited.add(href)
                    page = http.fetch_page(href, allow_pdf=True)
                    if page and is_url_blocked(page.final_url, http.blocked_domains):
                        continue
                    if page and page.text:
                        text = f"Search Title: {title}\nSearch Snippet: {snippet}\n\n{page.text[:13000]}"
                        emails = list(dict.fromkeys(page.emails + extract_emails_from_text(snippet)))
                        final_url = page.final_url
                    else:
                        text = f"Search Title: {title}\nSearch Snippet: {snippet}"
                        emails = extract_emails_from_text(snippet)
                        final_url = href

                    # Keep only leads with real content or at least one candidate email
                    if len(text) < 120 and not emails:
                        continue

                    track_hint = track_key if track_key in {"private_job", "govt_project", "faculty_pi"} else "auto"
                    leads.append(
                        RawLead(
                            source_name=f"Deep Web Search ({track_key})",
                            source_type="web_search",
                            track_hint=track_hint,
                            title=title or (page.title if page else "Web Search Lead"),
                            source_url=final_url,
                            raw_text=text,
                            candidate_emails=emails,
                        )
                    )
                    track_collected += 1

                # Polite spacing between search queries to avoid DuckDuckGo throttling
                time.sleep(0.8)

    logger.info("Deep web search collected %d raw leads", len(leads))
    return leads
