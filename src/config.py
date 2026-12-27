"""Configuration loader combining `.env` secrets/settings and `config/sources.yaml`."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


@dataclass
class Settings:
    """Typed runtime configuration loaded from `.env` and `config/sources.yaml`."""

    project_root: Path = PROJECT_ROOT
    data_dir: Path = PROJECT_ROOT / "data"
    drafts_dir: Path = PROJECT_ROOT / "data" / "drafts"
    exports_dir: Path = PROJECT_ROOT / "data" / "exports"
    logs_dir: Path = PROJECT_ROOT / "logs"
    db_path: Path = PROJECT_ROOT / "data" / "applications.db"
    cv_cache_path: Path = PROJECT_ROOT / "data" / "cv_cache.json"
    review_xlsx_path: Path = PROJECT_ROOT / "data" / "shortlist_for_review.xlsx"
    review_html_path: Path = PROJECT_ROOT / "data" / "review_checklist.html"
    review_md_path: Path = PROJECT_ROOT / "data" / "review_checklist.md"
    audit_csv_path: Path = PROJECT_ROOT / "data" / "applications_log.csv"
    sources_yaml_path: Path = PROJECT_ROOT / "config" / "sources.yaml"

    # Safety
    dry_run: bool = True

    # Gemini API
    gemini_api_key: str = ""
    gemini_extraction_model: str = "gemini-3.5-flash-lite"
    gemini_drafting_model: str = "gemini-3.5-flash-lite"

    # Gmail SMTP (local PC / Termux) or Free HTTPS Relay (Render Free Tier)
    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_relay_url: str = ""
    gmail_relay_secret: str = ""
    sender_name: str = ""

    # CV attachment
    cv_path: Path = PROJECT_ROOT / "Your_CV.pdf"

    # Rate limits & safety delays
    daily_send_limit: int = 20
    min_delay_seconds: int = 60
    max_delay_seconds: int = 120

    # Candidate calibration
    has_net_gate: bool = False
    min_monthly_salary_inr: int = 35000
    keep_good_projects_below_floor: bool = True
    priority_region: str = "North India"

    # Discovery controls
    target_discovery_count: int = 150
    http_timeout_seconds: int = 20
    max_subpages_per_site: int = 6
    enable_mx_check: bool = True
    log_level: str = "INFO"

    # Loaded YAML source configuration
    sources: dict[str, Any] = field(default_factory=dict)

    def ensure_dirs(self) -> None:
        """Create required runtime directories if they do not exist."""
        for directory in (self.data_dir, self.drafts_dir, self.exports_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def has_gemini_key(self) -> bool:
        key = self.gemini_api_key.strip()
        return bool(key) and "your_free_gemini_api_key" not in key.lower()

    @property
    def has_gmail_relay(self) -> bool:
        return self.gmail_relay_url.strip().startswith("https://script.google.com/")

    @property
    def has_gmail_credentials(self) -> bool:
        addr = self.gmail_address.strip()
        pwd = self.gmail_app_password.strip()
        return bool(addr) and bool(pwd) and "xxxx" not in pwd.lower()

    @property
    def can_send_email(self) -> bool:
        return self.has_gmail_relay or self.has_gmail_credentials


def load_settings(env_file: Path | None = None) -> Settings:
    """Load environment variables and YAML source configuration into Settings."""
    env_path = env_file or (PROJECT_ROOT / ".env")
    if env_path.exists():
        load_dotenv(env_path, override=False)

    cv_rel = os.getenv("CV_PATH", "Your_CV.pdf").strip()
    cv_path = Path(cv_rel)
    if not cv_path.is_absolute():
        cv_path = PROJECT_ROOT / cv_path

    settings = Settings(
        dry_run=_parse_bool(os.getenv("DRY_RUN"), True),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_extraction_model=os.getenv("GEMINI_EXTRACTION_MODEL", "gemini-3.5-flash-lite").strip(),
        gemini_drafting_model=os.getenv("GEMINI_DRAFTING_MODEL", "gemini-3.5-flash-lite").strip(),
        gmail_address=os.getenv("GMAIL_ADDRESS", "").strip(),
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip(),
        gmail_relay_url=os.getenv("GMAIL_RELAY_URL", "").strip(),
        gmail_relay_secret=os.getenv("GMAIL_RELAY_SECRET", "").strip(),
        sender_name=os.getenv("SENDER_NAME", "").strip(),
        cv_path=cv_path,
        daily_send_limit=_parse_int(os.getenv("DAILY_SEND_LIMIT"), 20),
        min_delay_seconds=_parse_int(os.getenv("MIN_DELAY_SECONDS"), 60),
        max_delay_seconds=_parse_int(os.getenv("MAX_DELAY_SECONDS"), 120),
        has_net_gate=_parse_bool(os.getenv("HAS_NET_GATE"), False),
        min_monthly_salary_inr=_parse_int(os.getenv("MIN_MONTHLY_SALARY_INR"), 35000),
        keep_good_projects_below_floor=_parse_bool(
            os.getenv("KEEP_GOOD_PROJECTS_BELOW_FLOOR"), True
        ),
        priority_region=os.getenv("PRIORITY_REGION", "North India").strip(),
        target_discovery_count=_parse_int(os.getenv("TARGET_DISCOVERY_COUNT"), 150),
        http_timeout_seconds=_parse_int(os.getenv("HTTP_TIMEOUT_SECONDS"), 20),
        max_subpages_per_site=_parse_int(os.getenv("MAX_SUBPAGES_PER_SITE"), 6),
        enable_mx_check=_parse_bool(os.getenv("ENABLE_MX_CHECK"), True),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )

    if settings.sources_yaml_path.exists():
        with settings.sources_yaml_path.open("r", encoding="utf-8") as fh:
            settings.sources = yaml.safe_load(fh) or {}

    settings.ensure_dirs()
    return settings
