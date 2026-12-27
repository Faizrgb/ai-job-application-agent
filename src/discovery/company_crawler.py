"""Deep crawler for curated private biotech, clinical genomics, and life-sciences consulting firms."""

from __future__ import annotations

import time
from typing import Any

from src.http_client import PoliteHTTPClient, filter_promising_sublinks
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.companies")

CAREER_SUBLINK_PATTERNS = [
    "career",
    "job",
    "opening",
    "hiring",
    "join",
    "bioinformatics",
    "genomics",
    "analyst",
    "scientist",
    "associate",
    "consultant",
    "data",
    "ngs",
    "contact",
    "campus",
    "fresher",
]


def discover_company_leads(
    http: PoliteHTTPClient,
    companies: list[dict[str, Any]],
    *,
    max_subpages: int = 4,
    max_total: int | None = None,
    max_seconds: int = 90,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """
    Visit official careers & contact pages of curated Indian biotech, genomics, and
    life-sciences consulting firms to extract real open roles and verifiable HR/careers emails.
    """
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()
    started = time.monotonic()

    for comp in companies:
        if max_total is not None and len(leads) >= max_total:
            break
        if (time.monotonic() - started) >= max_seconds:
            logger.info("Company crawler reached %ds time budget (%d leads)", max_seconds, len(leads))
            break
        name = comp.get("name", "Company")
        sector = comp.get("sector", "Biotech / Life Sciences")
        location = comp.get("location", "India")
        domain = comp.get("domain", "")
        urls = comp.get("urls", [])

        collected_text_parts: list[str] = []
        collected_emails: list[str] = []
        primary_url = urls[0] if urls else ""

        for url in urls:
            logger.info("Inspecting private company: %s (%s)", name, url)
            page = http.fetch_page(url, allow_pdf=False)
            if not page:
                continue

            if not primary_url:
                primary_url = page.final_url

            if page.text:
                collected_text_parts.append(f"=== PAGE: {page.final_url} ===\n{page.text[:6000]}")
            for em in page.emails:
                if em not in collected_emails:
                    collected_emails.append(em)

            # Follow promising job/opening/careers sublinks on the same domain
            sublinks = filter_promising_sublinks(
                page.links,
                base_domain=domain,
                positive_patterns=CAREER_SUBLINK_PATTERNS,
                max_links=max_subpages,
            )
            for sub_url, anchor_text in sublinks:
                if sub_url in visited or sub_url in urls:
                    continue
                sub_page = http.fetch_page(sub_url, allow_pdf=False)
                if not sub_page:
                    continue
                for em in sub_page.emails:
                    if em not in collected_emails:
                        collected_emails.append(em)

                # If the subpage looks like a specific job opening, emit it as its own lead
                sub_low = sub_page.text.lower()
                if any(
                    tok in sub_low
                    for tok in (
                        "bioinformatics",
                        "genomics",
                        "ngs",
                        "computational",
                        "analyst",
                        "associate",
                        "scientist",
                        "life sciences",
                        "pharma",
                        "molecular",
                        "biotech",
                    )
                ) and any(tok in sub_low for tok in ("responsibilities", "qualifications", "apply", "experience", "role")):
                    visited.add(sub_url)
                    combined_emails = list(dict.fromkeys(sub_page.emails + collected_emails))
                    leads.append(
                        RawLead(
                            source_name=f"{name} Careers",
                            source_type="company_crawl",
                            track_hint="private_job",
                            title=anchor_text or sub_page.title or f"{name} Opening",
                            organization_hint=name,
                            location_hint=location,
                            source_url=sub_page.final_url,
                            raw_text=(
                                f"Company: {name} | Sector: {sector} | Location: {location}\n"
                                f"Known verified company emails: {', '.join(combined_emails)}\n\n"
                                f"{sub_page.text[:10000]}"
                            ),
                            candidate_emails=combined_emails,
                            extra_metadata={"sector": sector},
                        )
                    )

        # Also emit an organization-level lead if we found verifiable HR/careers emails on its site
        if primary_url and primary_url not in visited and collected_text_parts:
            visited.add(primary_url)
            leads.append(
                RawLead(
                    source_name=f"{name} Official Site",
                    source_type="company_crawl",
                    track_hint="private_job",
                    title=f"{name} — {sector} (Direct Careers/HR Outreach)",
                    organization_hint=name,
                    location_hint=location,
                    source_url=primary_url,
                    raw_text=(
                        f"Company: {name}\nSector: {sector}\nLocation: {location}\n\n"
                        + "\n\n".join(collected_text_parts)[:13000]
                    ),
                    candidate_emails=collected_emails,
                    extra_metadata={"sector": sector},
                )
            )

    logger.info("Private company crawler collected %d raw leads", len(leads))
    return leads
