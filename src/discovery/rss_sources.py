"""RSS feed discovery for BioTecNika, IndiaBioscience, BioStars, and similar bio job boards."""

from __future__ import annotations

from typing import Any

import feedparser

from src.email_verifier import extract_emails_from_text
from src.http_client import PoliteHTTPClient, is_url_blocked
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.rss")

RELEVANT_TITLE_TOKENS = (
    "bioinformatics",
    "computational",
    "genomics",
    "ngs",
    "sequencing",
    "amr",
    "antimicrobial",
    "structural",
    "molecular",
    "docking",
    "aiims",
    "csir",
    "igib",
    "thsti",
    "nii",
    "rcb",
    "nipgr",
    "icgeb",
    "icmr",
    "jmi",
    "jnu",
    "du",
    "amu",
    "iit",
    "iiit",
    "imtech",
    "cdri",
    "nbri",
    "ccmb",
    "nibmg",
    "project associate",
    "research associate",
    "research assistant",
    "project assistant",
    "biocurator",
    "genome",
    "analyst",
    "data",
    "python",
    "life science",
    "biotech",
    "msc",
    "m.sc",
    "medgenome",
    "strand",
    "elucidata",
    "procdna",
    "iqvia",
    "syngene",
    "eurofins",
)


def discover_rss_leads(
    http: PoliteHTTPClient,
    feeds: list[dict[str, Any]],
    *,
    max_per_feed: int = 20,
    max_total: int | None = None,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """Fetch open bio/life-science RSS feeds and inspect full article pages for emails & details."""
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()

    for feed_cfg in feeds:
        if max_total is not None and len(leads) >= max_total:
            break
        feed_name = feed_cfg.get("name", "RSS Feed")
        feed_url = feed_cfg.get("url", "")
        track_hint = feed_cfg.get("track_hint", "auto")
        if not feed_url:
            continue

        logger.info("Fetching RSS feed: %s", feed_name)
        try:
            # Fetch raw XML through PoliteHTTPClient (strict timeout, no hanging feedparser socket)
            resp = http._get_with_retry(feed_url)
            parsed = feedparser.parse(resp.text)
        except Exception as exc:
            logger.warning("RSS fetch/parse failed for %s: %s", feed_name, exc)
            continue

        count = 0
        for entry in parsed.entries:
            if count >= max_per_feed or (max_total is not None and len(leads) >= max_total):
                break
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            summary = (entry.get("summary") or entry.get("description") or "").strip()
            published = (entry.get("published") or entry.get("updated") or "").strip()

            if not link or link in visited or is_url_blocked(link, http.blocked_domains):
                continue

            combined_hint = f"{title} {summary}".lower()
            if not any(tok in combined_hint for tok in RELEVANT_TITLE_TOKENS):
                continue

            # Fetch full listing page to get actual HR/PI email, stipend, deadline, and eligibility
            full_page = http.fetch_page(link, allow_pdf=True)
            body_text = full_page.text if full_page and full_page.text else summary
            emails = full_page.emails if full_page else extract_emails_from_text(summary)

            # On BioTecNika/IndiaBioscience, articles often link directly to an official institute PDF circular
            if full_page and not emails and full_page.links:
                for sub_url, anchor in full_page.links:
                    if sub_url.lower().endswith(".pdf") and any(
                        tok in f"{anchor} {sub_url}".lower()
                        for tok in ("notification", "advt", "circular", "vacancy", "download", "apply", "project")
                    ):
                        pdf_page = http.fetch_page(sub_url, allow_pdf=True)
                        if pdf_page and pdf_page.text:
                            body_text = f"{body_text}\n\n=== ATTACHED CIRCULAR ({sub_url}) ===\n{pdf_page.text[:8000]}"
                            emails = list(dict.fromkeys(emails + pdf_page.emails))
                            break

            visited.add(link)
            count += 1
            leads.append(
                RawLead(
                    source_name=feed_name,
                    source_type="rss",
                    track_hint=track_hint if track_hint in {"private_job", "govt_project", "faculty_pi", "auto"} else "auto",
                    title=title or (full_page.title if full_page else "RSS Job"),
                    source_url=link,
                    raw_text=body_text[:14000],
                    published_at=published,
                    candidate_emails=emails,
                )
            )

    logger.info("RSS discovery collected %d raw leads", len(leads))
    return leads
