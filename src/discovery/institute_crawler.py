"""Deep crawler for Indian academic & government institutes (vacancy circulars + faculty/PI research pages)."""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from src.email_verifier import extract_emails_from_text
from src.http_client import PoliteHTTPClient, filter_promising_sublinks
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.institutes")

VACANCY_SUBLINK_PATTERNS = [
    "project",
    "associate",
    "bioinformatics",
    "computational",
    "genomics",
    "research",
    "vacancy",
    "vacancies",
    "recruit",
    "position",
    "job",
    "jrf",
    "srf",
    "assistant",
    "technical",
    "advertisement",
    "advt",
    "walk-in",
    "walkin",
    "notification",
    "amr",
    "microbiology",
    "biotech",
    "genetics",
]

FACULTY_SUBLINK_PATTERNS = [
    "faculty",
    "scientist",
    "people",
    "profile",
    "bioinformatics",
    "computational",
    "genomics",
    "structural",
    "microbiology",
    "biotechnology",
    "amr",
    "antimicrobial",
    "resistance",
    "protein",
    "molecular",
    "genetics",
    "research",
    "lab",
    "group",
    "dr-",
    "prof",
]

RESEARCH_SIGNAL_TERMS = (
    "bioinformatics",
    "computational biology",
    "antimicrobial resistance",
    "amr",
    "beta-lactamase",
    "escherichia coli",
    "e. coli",
    "genomics",
    "ngs",
    "rna-seq",
    "transcriptomics",
    "metagenomics",
    "structural biology",
    "structural bioinformatics",
    "protein structure",
    "homology",
    "molecular docking",
    "alphafold",
    "drug discovery",
    "systems biology",
    "machine learning",
    "deep learning",
    "sequence analysis",
    "functional genomics",
    "pathogen",
    "clinical genomics",
)


def _split_directory_into_faculty_blocks(
    text: str, emails: list[str], institute_name: str, region: str, page_url: str
) -> list[RawLead]:
    """
    When a faculty directory page lists multiple professors inline with emails,
    slice the surrounding context around each relevant professor's email into its own lead.
    """
    leads: list[RawLead] = []
    lower = text.lower()
    seen_emails: set[str] = set()

    for email in emails:
        if email in seen_emails:
            continue
        idx = lower.find(email.lower())
        if idx == -1:
            continue
        start = max(0, idx - 650)
        end = min(len(text), idx + 650)
        snippet = text[start:end].strip()
        snip_low = snippet.lower()

        matched_terms = [t for t in RESEARCH_SIGNAL_TERMS if t in snip_low]
        if not matched_terms:
            continue

        seen_emails.add(email)
        # Try to extract professor/scientist name near the email
        name_match = re.search(
            r"(?:Prof\.?|Professor|Dr\.?)\s+[A-Z][A-Za-z.\s]{2,45}",
            snippet,
        )
        title_label = (
            f"Faculty / PI Inquiry: {name_match.group(0).strip()} ({', '.join(matched_terms[:3])})"
            if name_match
            else f"Faculty / PI Inquiry at {institute_name} ({', '.join(matched_terms[:3])})"
        )
        leads.append(
            RawLead(
                source_name=f"{institute_name} Faculty Directory",
                source_type="institute_crawl",
                track_hint="faculty_pi",
                title=title_label,
                organization_hint=institute_name,
                location_hint=region,
                source_url=f"{page_url}#email={email}",
                raw_text=snippet,
                candidate_emails=[email],
                extra_metadata={"matched_terms": ", ".join(matched_terms[:6])},
            )
        )
    return leads


def _crawl_single_institute(
    http: PoliteHTTPClient,
    inst: dict[str, Any],
    *,
    include_vacancies: bool,
    include_faculty: bool,
    max_subpages: int,
    visited: set[str],
    visited_lock: threading.Lock,
    deadline_ts: float,
) -> list[RawLead]:
    """Crawl vacancy pages (HTML+PDF) and faculty/research pages for a single institute."""
    inst_leads: list[RawLead] = []
    inst_name = inst.get("name", "Institute")
    region = inst.get("region", "India")
    domain = inst.get("search_domain", "")

    def _claim_url(u: str) -> bool:
        with visited_lock:
            if u in visited:
                return False
            visited.add(u)
            return True

    # 1. Official Vacancy / Recruitment Pages (+ linked PDF circulars & detail pages)
    if include_vacancies:
        for vac_url in inst.get("vacancy_urls", []):
            if time.monotonic() >= deadline_ts:
                return inst_leads
            logger.info("Crawling vacancies: %s (%s)", inst_name, vac_url)
            page = http.fetch_page(vac_url)
            if not page:
                continue

            if page.emails and any(
                t in page.text.lower()
                for t in RESEARCH_SIGNAL_TERMS + ("project associate", "bioinformatics")
            ):
                if _claim_url(page.final_url):
                    inst_leads.append(
                        RawLead(
                            source_name=f"{inst_name} Vacancies",
                            source_type="institute_crawl",
                            track_hint="govt_project",
                            title=page.title or f"{inst_name} Project Positions",
                            organization_hint=inst_name,
                            location_hint=region,
                            source_url=page.final_url,
                            raw_text=page.text[:14000],
                            candidate_emails=page.emails,
                        )
                    )

            sublinks = filter_promising_sublinks(
                page.links,
                base_domain=domain,
                positive_patterns=VACANCY_SUBLINK_PATTERNS,
                max_links=max_subpages,
            )
            for sub_url, anchor_text in sublinks:
                if time.monotonic() >= deadline_ts:
                    break
                if not _claim_url(sub_url):
                    continue
                sub_page = http.fetch_page(sub_url, allow_pdf=True)
                if not sub_page or len(sub_page.text) < 120:
                    continue
                sub_low = sub_page.text.lower()
                if not any(
                    t in sub_low
                    for t in (
                        "bioinformatics",
                        "computational",
                        "genomics",
                        "biotechnology",
                        "life science",
                        "molecular biology",
                        "microbiology",
                        "project associate",
                        "research associate",
                        "research assistant",
                        "antimicrobial",
                        "protein",
                        "ngs",
                    )
                ):
                    continue
                emails = sub_page.emails or extract_emails_from_text(sub_page.text)
                inst_leads.append(
                    RawLead(
                        source_name=f"{inst_name} Circular",
                        source_type="institute_crawl",
                        track_hint="govt_project",
                        title=anchor_text or sub_page.title or f"{inst_name} Opening",
                        organization_hint=inst_name,
                        location_hint=region,
                        source_url=sub_page.final_url,
                        raw_text=sub_page.text[:14000],
                        candidate_emails=emails,
                    )
                )

    # 2. Official Faculty / Research / Projects Pages (find matching PIs to email)
    if include_faculty:
        for fac_url in inst.get("faculty_urls", []):
            if time.monotonic() >= deadline_ts:
                return inst_leads
            logger.info("Crawling faculty/research: %s (%s)", inst_name, fac_url)
            page = http.fetch_page(fac_url)
            if not page:
                continue

            if page.emails:
                inline_leads = _split_directory_into_faculty_blocks(
                    page.text, page.emails, inst_name, region, page.final_url
                )
                for fl in inline_leads:
                    if _claim_url(fl.source_url):
                        inst_leads.append(fl)

            fac_sublinks = filter_promising_sublinks(
                page.links,
                base_domain=domain,
                positive_patterns=FACULTY_SUBLINK_PATTERNS,
                max_links=max_subpages,
            )
            for sub_url, anchor_text in fac_sublinks:
                if time.monotonic() >= deadline_ts:
                    break
                if not _claim_url(sub_url):
                    continue
                sub_page = http.fetch_page(sub_url, allow_pdf=False)
                if not sub_page or not sub_page.emails:
                    continue
                sub_low = sub_page.text.lower()
                matched_terms = [t for t in RESEARCH_SIGNAL_TERMS if t in sub_low]
                if not matched_terms:
                    continue
                inst_leads.append(
                    RawLead(
                        source_name=f"{inst_name} Faculty Page",
                        source_type="institute_crawl",
                        track_hint="faculty_pi",
                        title=anchor_text or sub_page.title or f"{inst_name} Faculty",
                        organization_hint=inst_name,
                        location_hint=region,
                        source_url=sub_page.final_url,
                        raw_text=sub_page.text[:12000],
                        candidate_emails=sub_page.emails,
                        extra_metadata={"matched_terms": ", ".join(matched_terms[:6])},
                    )
                )

    return inst_leads


def discover_institute_leads(
    http: PoliteHTTPClient,
    institutes: list[dict[str, Any]],
    *,
    include_vacancies: bool = True,
    include_faculty: bool = True,
    max_subpages: int = 6,
    max_total: int | None = None,
    max_seconds: int = 120,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """Concurrently inspect all configured Indian institute vacancy pages (HTML+PDF) and faculty/research pages."""
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()
    visited_lock = threading.Lock()
    deadline_ts = time.monotonic() + max_seconds

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(
                _crawl_single_institute,
                http,
                inst,
                include_vacancies=include_vacancies,
                include_faculty=include_faculty,
                max_subpages=max_subpages,
                visited=visited,
                visited_lock=visited_lock,
                deadline_ts=deadline_ts,
            )
            for inst in institutes
        ]
        for fut in as_completed(futures):
            try:
                batch = fut.result()
                for lead in batch:
                    if max_total is not None and len(leads) >= max_total:
                        break
                    leads.append(lead)
            except Exception as exc:
                logger.debug("Institute crawl worker error: %s", exc)

    logger.info("Institute crawler collected %d raw leads across %d institutes", len(leads), len(institutes))
    return leads
