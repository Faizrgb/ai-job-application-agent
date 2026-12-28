"""Parse and cache the user's unaltered PDF CV as the single source of truth for the candidate profile."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from pypdf import PdfReader

from src.logger import get_logger
from src.models import CVProfile

logger = get_logger("cv_parser")

SECTION_HEADERS = {
    "SUMMARY",
    "EDUCATION",
    "RESEARCH & PROJECT EXPERIENCE",
    "SKILLS",
    "PUBLICATIONS & BOOK CHAPTERS",
    "CERTIFICATIONS & TRAINING",
    "RESEARCH INTERESTS",
}


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file without modifying it."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def extract_pdf_text(pdf_path: Path) -> str:
    """Extract clean text from all pages of a PDF using pypdf."""
    reader = PdfReader(str(pdf_path))
    pages_text: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        pages_text.append(text.strip())
    return "\n\n".join(pages_text).strip()


def _split_sections(raw_text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {"HEADER": []}
    current = "HEADER"
    for raw_line in raw_text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        upper = line.upper()
        if upper in SECTION_HEADERS:
            current = upper
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return sections


def parse_cv(cv_path: Path, cache_path: Path | None = None) -> CVProfile:
    """Parse candidate CV PDF into a structured CVProfile, using SHA-256 cache if fresh."""
    if not cv_path.exists():
        raise FileNotFoundError(f"CV file not found at: {cv_path}")

    file_hash = compute_file_sha256(cv_path)

    if cache_path and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("sha256") == file_hash:
                logger.debug("Loaded parsed CV profile from cache (%s)", file_hash[:10])
                return CVProfile(**cached)
        except Exception as exc:
            logger.warning("CV cache invalid, re-parsing PDF: %s", exc)

    logger.info("Parsing CV PDF: %s", cv_path.name)
    raw_text = extract_pdf_text(cv_path)
    sections = _split_sections(raw_text)

    header_lines = sections.get("HEADER", [])
    header_text = " ".join(header_lines)

    # Smart candidate name picker: skip PDF watermarks, page banners, emails, phone numbers, and "Resume/CV" titles
    _skip_name_words = (
        "curriculum vitae",
        "resume",
        "fictional",
        "sample cv",
        "page ",
        "confidential",
        "not for real",
        "http",
        "linkedin",
        "github",
        "@",
    )
    full_name = "Candidate"
    for line in header_lines[:8]:
        low = line.lower()
        if any(w in low for w in _skip_name_words):
            continue
        if re.search(r"\d", line):
            continue
        words = [w for w in re.split(r"[\s|•,-]+", line) if w]
        if 2 <= len(words) <= 4 and all(re.match(r"^[A-Za-z.']+$", w) for w in words):
            full_name = " ".join(words).title()
            break
    if full_name == "Candidate" and header_lines:
        # Fallback to first clean short line
        for line in header_lines[:4]:
            if "@" not in line and len(line) <= 45:
                full_name = line.title()
                break

    email_match = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", header_text)
    phone_match = re.search(r"\+?\d[\d\s-]{8,15}", header_text)
    linkedin_match = re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w-]+", header_text, re.I)
    github_match = re.search(r"(?:https?://)?(?:www\.)?github\.com/[\w-]+", header_text, re.I)

    location = "New Delhi, India"
    if "|" in header_text:
        parts = [p.strip() for p in header_text.split("|")]
        for part in parts:
            if "india" in part.lower() or "delhi" in part.lower():
                # Strip leading name if concatenated on same line
                cleaned = re.sub(re.escape(full_name), "", part, flags=re.I).strip()
                if cleaned:
                    location = cleaned
                    break

    profile = CVProfile(
        sha256=file_hash,
        full_name=full_name,
        location=location,
        phone=phone_match.group(0).strip() if phone_match else "",
        email=email_match.group(0).strip() if email_match else "",
        linkedin=linkedin_match.group(0).strip() if linkedin_match else "",
        github=github_match.group(0).strip() if github_match else "",
        summary=" ".join(sections.get("SUMMARY", [])),
        education=sections.get("EDUCATION", []),
        projects_and_research=sections.get("RESEARCH & PROJECT EXPERIENCE", []),
        skills=sections.get("SKILLS", []),
        publications=sections.get("PUBLICATIONS & BOOK CHAPTERS", []),
        certifications=sections.get("CERTIFICATIONS & TRAINING", []),
        research_interests=sections.get("RESEARCH INTERESTS", []),
        raw_text=raw_text,
    )

    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(profile.model_dump_json(indent=2), encoding="utf-8")

    return profile


def format_profile_for_prompt(profile: CVProfile, has_net_gate: bool = False) -> str:
    """Produce a compact, strictly factual grounding block for LLM extraction and drafting."""
    net_line = (
        "Holds CSIR-NET/GATE qualification."
        if has_net_gate
        else "Does NOT currently hold GATE / CSIR-NET / DBT-BET / JRF qualification."
    )
    return (
        f"CANDIDATE FACTUAL PROFILE (SINGLE SOURCE OF TRUTH — DO NOT INVENT ANYTHING):\n"
        f"Name: {profile.full_name}\n"
        f"Location: {profile.location}\n"
        f"Contact: {profile.phone} | {profile.email} | {profile.linkedin} | {profile.github}\n"
        f"Exam Status: {net_line}\n\n"
        f"SUMMARY:\n{profile.summary}\n\n"
        f"EDUCATION:\n" + "\n".join(f"- {item}" for item in profile.education) + "\n\n"
        f"RESEARCH & PROJECT EXPERIENCE:\n"
        + "\n".join(f"- {item}" for item in profile.projects_and_research)
        + "\n\n"
        f"SKILLS:\n" + "\n".join(f"- {item}" for item in profile.skills) + "\n\n"
        f"PUBLICATIONS & BOOK CHAPTERS:\n"
        + "\n".join(f"- {item}" for item in profile.publications)
        + "\n\n"
        f"CERTIFICATIONS & TRAINING:\n"
        + "\n".join(f"- {item}" for item in profile.certifications)
        + "\n\n"
        f"RESEARCH INTERESTS:\n" + " ".join(profile.research_interests)
    )
