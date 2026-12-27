"""Free, zero-auth public remote job JSON APIs (Remotive, Arbeitnow)."""

from __future__ import annotations

from typing import Any

from bs4 import BeautifulSoup

from src.email_verifier import extract_emails_from_text
from src.http_client import PoliteHTTPClient, is_url_blocked
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery.apis")

API_RELEVANT_TERMS = (
    "bioinformatics",
    "computational biology",
    "genomics",
    "clinical genomics",
    "life science",
    "biotech",
    "pharma",
    "ngs",
    "rna-seq",
    "proteomics",
    "healthcare analytics",
    "biostatistics",
    "molecular biology",
    "drug discovery",
)

INDIA_OR_GLOBAL_TERMS = ("india", "worldwide", "anywhere", "global", "remote", "apac", "asia")


def _html_to_text(html_str: str) -> str:
    if not html_str:
        return ""
    return BeautifulSoup(html_str, "lxml").get_text(separator="\n", strip=True)


def discover_api_leads(
    http: PoliteHTTPClient,
    apis: list[dict[str, Any]],
    *,
    seen_urls: set[str] | None = None,
) -> list[RawLead]:
    """Query free public remote job JSON APIs and filter for India/Worldwide bio/life-science roles."""
    leads: list[RawLead] = []
    visited = seen_urls if seen_urls is not None else set()

    for api_cfg in apis:
        name = api_cfg.get("name", "Public API")
        url = api_cfg.get("url", "")
        kind = api_cfg.get("kind", "")
        if not url:
            continue

        logger.info("Querying public JSON API: %s", name)
        payload = http.fetch_json(url)
        if not isinstance(payload, dict):
            continue

        if kind == "remotive":
            jobs = payload.get("jobs") or []
            for item in jobs:
                job_url = (item.get("url") or "").strip()
                if not job_url or job_url in visited or is_url_blocked(job_url, http.blocked_domains):
                    continue
                title = (item.get("title") or "").strip()
                company = (item.get("company_name") or "").strip()
                loc = (item.get("candidate_required_location") or "Remote").strip()
                salary = (item.get("salary") or "").strip()
                desc_text = _html_to_text(item.get("description") or "")

                combined = f"{title} {desc_text}".lower()
                if not any(t in combined for t in API_RELEVANT_TERMS):
                    continue
                if loc and not any(g in loc.lower() for g in INDIA_OR_GLOBAL_TERMS):
                    continue

                emails = extract_emails_from_text(desc_text)
                visited.add(job_url)
                leads.append(
                    RawLead(
                        source_name=name,
                        source_type="api",
                        track_hint="private_job",
                        title=title,
                        organization_hint=company,
                        location_hint=loc,
                        source_url=job_url,
                        raw_text=f"Company: {company}\nTitle: {title}\nLocation: {loc}\nSalary: {salary}\n\n{desc_text}"[:12000],
                        published_at=str(item.get("publication_date") or ""),
                        candidate_emails=emails,
                    )
                )

        elif kind == "arbeitnow":
            jobs = payload.get("data") or []
            for item in jobs:
                job_url = (item.get("url") or "").strip()
                if not job_url or job_url in visited or is_url_blocked(job_url, http.blocked_domains):
                    continue
                title = (item.get("title") or "").strip()
                company = (item.get("company_name") or "").strip()
                loc = (item.get("location") or "").strip()
                remote = bool(item.get("remote"))
                desc_text = _html_to_text(item.get("description") or "")

                combined = f"{title} {desc_text}".lower()
                if not any(t in combined for t in API_RELEVANT_TERMS):
                    continue
                if not (remote or "india" in loc.lower()):
                    continue

                emails = extract_emails_from_text(desc_text)
                visited.add(job_url)
                leads.append(
                    RawLead(
                        source_name=name,
                        source_type="api",
                        track_hint="private_job",
                        title=title,
                        organization_hint=company,
                        location_hint=f"{loc} (Remote)" if remote else loc,
                        source_url=job_url,
                        raw_text=f"Company: {company}\nTitle: {title}\nLocation: {loc}\nRemote: {remote}\n\n{desc_text}"[:12000],
                        candidate_emails=emails,
                    )
                )

    logger.info("Public API discovery collected %d raw leads", len(leads))
    return leads
