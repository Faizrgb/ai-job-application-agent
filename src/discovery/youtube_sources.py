"""Zero-cost YouTube hiring intelligence via channel RSS feeds + DuckDuckGo YouTube search."""

from __future__ import annotations

import re
import time
from typing import Any

import feedparser

from src.email_verifier import extract_emails_from_text
from src.http_client import PoliteHTTPClient, is_url_blocked
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.youtube")

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

HIRING_VIDEO_KEYWORDS = (
    "job",
    "jobs",
    "hiring",
    "vacancy",
    "vacancies",
    "recruitment",
    "bioinformatics",
    "genomics",
    "computational",
    "csir",
    "aiims",
    "icmr",
    "dbt",
    "thsti",
    "igib",
    "project associate",
    "msc",
    "m.sc",
    "fresher",
    "private",
    "company",
    "companies",
    "lab",
    "salary",
    "lpa",
)


def _extract_linked_job_urls(text: str, blocked_domains: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    skip_hosts = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "twitter.com", "x.com", "t.me", "whatsapp.com")
    for raw_url in URL_RE.findall(text or ""):
        url = raw_url.rstrip(".,;:!?")
        lower = url.lower()
        if any(h in lower for h in skip_hosts):
            continue
        if is_url_blocked(url, blocked_domains):
            continue
        if url not in seen:
            seen.add(url)
            found.append(url)
    return found[:3]


def discover_youtube_leads(
    http: PoliteHTTPClient,
    youtube_cfg: dict[str, Any],
    *,
    max_videos: int = 18,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """
    Mine free YouTube RSS feeds (e.g., BioTecNika) and YouTube search results for
    actively hiring biotech/genomics companies and institute vacancies, following linked
    official job pages to extract verifiable HR/PI emails.
    """
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()

    # 1. Free YouTube Channel RSS Feeds (no API key required!)
    for ch in youtube_cfg.get("rss_channels", []):
        ch_name = ch.get("name", "YouTube Channel")
        ch_id = (ch.get("channel_id") or "").strip()
        if not ch_id:
            continue
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
        logger.info("Checking YouTube channel RSS: %s", ch_name)
        try:
            resp = http._get_with_retry(rss_url)
            parsed = feedparser.parse(resp.text)
        except Exception as exc:
            logger.warning("YouTube RSS failed for %s: %s", ch_name, exc)
            continue

        for entry in parsed.entries[:max_videos]:
            video_url = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            desc = (entry.get("summary") or entry.get("media_description") or "").strip()
            published = (entry.get("published") or "").strip()

            combined = f"{title} {desc}".lower()
            if not any(kw in combined for kw in HIRING_VIDEO_KEYWORDS):
                continue

            # Follow external job/article URLs referenced in the video description
            linked_urls = _extract_linked_job_urls(desc, http.blocked_domains)
            followed_any = False
            for ext_url in linked_urls:
                if ext_url in visited:
                    continue
                ext_page = http.fetch_page(ext_url, allow_pdf=True)
                if not ext_page or len(ext_page.text) < 100:
                    continue
                visited.add(ext_url)
                followed_any = True
                emails = list(dict.fromkeys(ext_page.emails + extract_emails_from_text(desc)))
                leads.append(
                    RawLead(
                        source_name=f"{ch_name} (Linked Job)",
                        source_type="youtube",
                        track_hint="auto",
                        title=ext_page.title or title,
                        source_url=ext_page.final_url,
                        raw_text=(
                            f"Discovered via YouTube video: {title} ({video_url})\n"
                            f"Video Summary: {desc[:1200]}\n\n"
                            f"=== LINKED PAGE ===\n{ext_page.text[:11000]}"
                        ),
                        published_at=published,
                        candidate_emails=emails,
                    )
                )

            # If video description itself contains emails without external link, capture it
            desc_emails = extract_emails_from_text(desc)
            if not followed_any and desc_emails and video_url and video_url not in visited:
                visited.add(video_url)
                leads.append(
                    RawLead(
                        source_name=ch_name,
                        source_type="youtube",
                        track_hint="auto",
                        title=title,
                        source_url=video_url,
                        raw_text=f"YouTube Video: {title}\nPublished: {published}\n\n{desc[:10000]}",
                        published_at=published,
                        candidate_emails=desc_emails,
                    )
                )

    # 2. Targeted YouTube Hiring Video Search via DuckDuckGo (`ddgs`)
    queries = youtube_cfg.get("search_queries", [])
    if queries:
        try:
            from ddgs import DDGS
        except Exception as exc:
            logger.warning("ddgs unavailable for YouTube search: %s", exc)
            return leads

        with DDGS() as ddgs:
            for query in queries:
                logger.info("Searching YouTube hiring videos: %s", query)
                try:
                    results = list(ddgs.text(query, max_results=6))
                except Exception as exc:
                    logger.warning("YouTube search query failed (%s): %s", query[:50], exc)
                    continue

                for item in results:
                    href = (item.get("href") or "").strip()
                    if href.startswith("/go/"):
                        href = f"https://www.startpage.com{href}"
                    title = (item.get("title") or "").strip()
                    snippet = (item.get("body") or "").strip()
                    if not href.startswith(("http://", "https://")) or href in visited:
                        continue

                    # Fetch watch page lightly to inspect description text for job links/emails
                    page = http.fetch_page(href, allow_pdf=False)
                    combined_text = f"{title}\n{snippet}\n" + (page.text[:6000] if page else "")
                    ext_urls = _extract_linked_job_urls(combined_text, http.blocked_domains)
                    for ext_url in ext_urls[:2]:
                        if ext_url in visited:
                            continue
                        ext_page = http.fetch_page(ext_url, allow_pdf=True)
                        if not ext_page or not ext_page.emails:
                            continue
                        visited.add(ext_url)
                        leads.append(
                            RawLead(
                                source_name="YouTube Hiring Search (Linked)",
                                source_type="youtube",
                                track_hint="auto",
                                title=ext_page.title or title,
                                source_url=ext_page.final_url,
                                raw_text=(
                                    f"Discovered via YouTube video: {title} ({href})\n\n"
                                    f"{ext_page.text[:11000]}"
                                ),
                                candidate_emails=ext_page.emails,
                            )
                        )
                time.sleep(1.0)

    logger.info("YouTube discovery collected %d raw leads", len(leads))
    return leads
