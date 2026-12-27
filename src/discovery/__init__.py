"""Unified multi-source discovery orchestrator across all three target tracks."""

from __future__ import annotations

from src.config import Settings
from src.discovery.api_sources import discover_api_leads
from src.discovery.company_crawler import discover_company_leads
from src.discovery.institute_crawler import discover_institute_leads
from src.discovery.rss_sources import discover_rss_leads
from src.discovery.youtube_sources import discover_youtube_leads
from src.discovery.web_search import discover_web_search_leads
from src.http_client import PoliteHTTPClient
from src.logger import get_logger
from src.models import RawLead

logger = get_logger("discovery")


def run_discovery(
    settings: Settings,
    *,
    tracks: str = "all",
    max_leads: int | None = None,
    existing_urls: set[str] | None = None,
) -> list[RawLead]:
    """
    Collect candidate openings & faculty leads from all configured $0-cost channels.
    `tracks` can be: 'all', 'academic' (Part 1: projects + faculty), 'private' (Part 2), 'projects', 'faculty'.
    """
    target_cap = max_leads or settings.target_discovery_count
    blocked = settings.sources.get("blocked_domains", [])
    seen_urls: set[str] = set(existing_urls or set())
    all_leads: list[RawLead] = []

    want_private = tracks in {"all", "private"}
    want_projects = tracks in {"all", "academic", "projects"}
    want_faculty = tracks in {"all", "academic", "faculty"}

    allowed_search_tracks: set[str] = set()
    if want_private:
        allowed_search_tracks.add("private_job")
    if want_projects:
        allowed_search_tracks.add("govt_project")
    if want_faculty:
        allowed_search_tracks.add("faculty_pi")

    def _extend(batch: list[RawLead]) -> None:
        for lead in batch:
            if len(all_leads) >= target_cap:
                break
            all_leads.append(lead)

    with PoliteHTTPClient(
        timeout_seconds=settings.http_timeout_seconds,
        blocked_domains=blocked,
    ) as http:
        is_quick = target_cap <= 25
        if tracks == "academic":
            # Part 1 dedicated budget: 55% deep web + LinkedIn search, 45% concurrent 30-institute crawl
            search_budget = max(10, int(target_cap * 0.55))
            inst_budget = max(10, target_cap - search_budget)
            comp_budget = 0
        elif tracks == "private":
            # Part 2 dedicated budget: 50% private company crawl, 50% deep web + LinkedIn + APIs
            search_budget = max(10, int(target_cap * 0.50))
            comp_budget = max(10, target_cap - search_budget)
            inst_budget = 0
        else:
            search_budget = max(6, target_cap // 2)
            comp_budget = max(3, target_cap // 4)
            inst_budget = max(3, target_cap // 4)

        # 1. Deep Web Search + LinkedIn Public Hiring Posts
        if len(all_leads) < target_cap:
            web_leads = discover_web_search_leads(
                http,
                settings.sources.get("web_search_queries", {}),
                allowed_tracks=allowed_search_tracks,
                results_per_query=4 if is_quick else 12,
                max_total=min(search_budget, target_cap - len(all_leads)),
                seen_urls=seen_urls,
            )
            _extend(web_leads)

        # 2. Curated Private Biotech, Clinical Genomics & Life-Sciences Consulting Companies
        if want_private and len(all_leads) < target_cap:
            comp_leads = discover_company_leads(
                http,
                settings.sources.get("private_companies", []),
                max_subpages=1 if is_quick else min(4, settings.max_subpages_per_site),
                max_total=min(comp_budget, target_cap - len(all_leads)),
                max_seconds=20 if is_quick else 150,
                seen_urls=seen_urls,
            )
            _extend(comp_leads)

        # 3. Official Indian Institutes (Concurrent crawl across all 30+ universities & CSIR/DBT/ICMR/IITs)
        if (want_projects or want_faculty) and len(all_leads) < target_cap:
            inst_leads = discover_institute_leads(
                http,
                settings.sources.get("academic_institutes", []),
                include_vacancies=want_projects,
                include_faculty=want_faculty,
                max_subpages=1 if is_quick else max(6, settings.max_subpages_per_site),
                max_total=min(inst_budget, target_cap - len(all_leads)),
                max_seconds=20 if is_quick else 120,
                seen_urls=seen_urls,
            )
            _extend(inst_leads)

        # 4. Bio & Govt RSS Feeds
        if (want_projects or want_private) and len(all_leads) < target_cap:
            rss_leads = discover_rss_leads(
                http,
                settings.sources.get("rss_feeds", []),
                max_per_feed=5 if is_quick else 20,
                max_total=target_cap - len(all_leads),
                seen_urls=seen_urls,
            )
            _extend(rss_leads)

        # 5. YouTube Hiring Channels & Video Search (BioTecNika, etc.)
        if (want_private or want_projects) and len(all_leads) < target_cap and (not is_quick):
            yt_leads = discover_youtube_leads(
                http,
                settings.sources.get("youtube_sources", {}),
                max_videos=18,
                seen_urls=seen_urls,
            )
            _extend(yt_leads)

        # 6. Free Public Remote JSON APIs (Remotive, Arbeitnow)
        if want_private and len(all_leads) < target_cap:
            api_leads = discover_api_leads(
                http,
                settings.sources.get("public_apis", []),
                seen_urls=seen_urls,
            )
            _extend(api_leads)

    logger.info("Total raw leads discovered across all channels: %d", len(all_leads))
    return all_leads
