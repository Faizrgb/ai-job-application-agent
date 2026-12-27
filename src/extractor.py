"""Gemini-powered structured extraction, anti-hallucination email verification, and calibrated scoring."""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from typing import Any

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.config import Settings
from src.cv_parser import format_profile_for_prompt
from src.email_verifier import extract_emails_from_text, verify_extracted_email
from src.logger import get_logger
from src.models import CVProfile, LLMExtractionResult, OpportunityRecord, RawLead
from src.storage import make_dedupe_key

logger = get_logger("extractor")


class TransientGeminiError(Exception):
    """Raised on Gemini 429 rate-limit or 5xx transient failures to trigger backoff."""


def _is_transient_gemini_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "resource_exhausted", "quota", "rate limit", "503", "500", "504", "timeout", "temporarily"))


def _parse_salary_inr_heuristic(text: str) -> tuple[str, int | None]:
    """Extract stated Indian monthly salary/stipend or LPA from raw text if explicitly present."""
    # Match monthly figures like "Rs. 31,000 + HRA", "₹ 35,000/- per month", "INR 40000"
    monthly_match = re.search(
        r"(?:rs\.?|inr|₹)\s*([1-9]\d{1,2}(?:,\d{3})+|\d{4,6})\s*(?:/-)?\s*(?:\+\s*(?:\d+%?\s*)?hra)?",
        text,
        re.IGNORECASE,
    )
    if monthly_match:
        raw_num = int(monthly_match.group(1).replace(",", ""))
        snippet = monthly_match.group(0).strip()
        if 8000 <= raw_num <= 250000:
            est = int(raw_num * 1.24) if "hra" in snippet.lower() else raw_num
            return snippet, est

    # Match annual LPA like "5 - 7 LPA" or "6.5 LPA"
    lpa_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:[-–to]+\s*(\d+(?:\.\d+)?))?\s*lpa\b", text, re.IGNORECASE)
    if lpa_match:
        low_lpa = float(lpa_match.group(1))
        monthly = int((low_lpa * 100000) / 12)
        return lpa_match.group(0).strip(), monthly

    return "Not disclosed", None


def _parse_deadline_status(deadline_str: str) -> tuple[str, bool]:
    """Check if a YYYY-MM-DD deadline string has already passed relative to today."""
    if not deadline_str:
        return "Uncertain", False
    low = deadline_str.strip().lower()
    if low in {"rolling", "open", "ongoing", "active lab"}:
        return "Rolling" if low == "rolling" else "Active Lab", False

    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(deadline_str.strip()[:10], fmt).date()
            if dt < date.today():
                return "Expired", True
            return "Open", False
        except ValueError:
            continue
    return "Uncertain", False


def _detect_north_india(location: str, organization: str, north_tokens: list[str]) -> bool:
    haystack = f"{location} {organization}".lower()
    return any(tok.lower() in haystack for tok in north_tokens)


class OpportunityExtractor:
    """Extracts structured, verified, calibrated opportunity records from RawLeads."""

    def __init__(self, settings: Settings, cv_profile: CVProfile, use_llm: bool = True) -> None:
        self.settings = settings
        self.cv_profile = cv_profile
        self.profile_block = format_profile_for_prompt(cv_profile, has_net_gate=settings.has_net_gate)
        self.use_llm = use_llm and settings.has_gemini_key
        self._genai_client: Any = None
        self._genai_types: Any = None

        if self.use_llm:
            try:
                from google import genai
                from google.genai import types

                self._genai_client = genai.Client(
                    api_key=settings.gemini_api_key,
                    http_options=types.HttpOptions(timeout=30000),
                )
                self._genai_types = types
                logger.info(
                    "Gemini extractor initialized (model=%s)",
                    settings.gemini_extraction_model,
                )
            except Exception as exc:
                logger.warning("Failed to initialize google-genai client (%s); falling back to heuristic mode", exc)
                self.use_llm = False
        else:
            logger.info("Running extractor in deterministic heuristic mode (no Gemini API call).")

    @retry(
        retry=retry_if_exception_type(TransientGeminiError),
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2.0, min=4, max=45),
        reraise=True,
    )
    def _call_gemini_structured(self, prompt: str) -> LLMExtractionResult:
        try:
            response = self._genai_client.models.generate_content(
                model=self.settings.gemini_extraction_model,
                contents=prompt,
                config=self._genai_types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=LLMExtractionResult,
                    temperature=0.1,
                ),
            )
            if getattr(response, "parsed", None) is not None:
                return response.parsed
            return LLMExtractionResult.model_validate_json(response.text)
        except Exception as exc:
            if _is_transient_gemini_error(exc):
                logger.warning("Gemini extraction rate-limited/transient error, backing off: %s", exc)
                raise TransientGeminiError(str(exc)) from exc
            raise

    def _build_extraction_prompt(self, lead: RawLead, candidates: list[str]) -> str:
        today_str = date.today().isoformat()
        return f"""You are a precise career research analyst evaluating a job posting, government research project circular, or academic faculty/PI profile for the candidate below.

TODAY'S DATE: {today_str}

{self.profile_block}

CANDIDATE CALIBRATION RULES:
1. Candidate does NOT hold GATE / CSIR-NET / DBT-BET / JRF. Mark net_gate_required='Mandatory' if a notice strictly requires NET/GATE/JRF with no non-NET option; otherwise 'No', 'Preferred', or 'Not Specified'.
2. Priority geography: North India (Delhi NCR, Gurugram, Noida, Faridabad, UP/Aligarh/Lucknow, Chandigarh, Uttarakhand) + Remote open to India; other Indian hubs (Bengaluru, Hyderabad, Pune, Mumbai) are acceptable secondary options.
3. Target salary/stipend floor: Rs. 35,000-40,000/month in-hand for private jobs. However, for strong research projects or faculty labs closely aligned with AMR, E. coli, Bioinformatics, NGS/RNA-seq, or Structural Biology/AlphaFold/Docking at top institutes, set is_high_value_project=true even if stipend is lower or not disclosed.
4. NEVER fabricate or guess an email address or contact name. Pick contact_email ONLY from the literally extracted candidate emails below (or return "" if none is an appropriate HR/recruiter/careers/PI email). For faculty_pi pages, ONLY select the professor/PI's OWN direct email — NEVER select a generic office/registrar/PRO/unrelated person's footer email.
5. Extract contact_name (HR / Recruiter / Professor / PI name), contact_phone_or_address, salary_or_stipend, pay_slab_notes (include known CSIR/DBT/ICMR project pay norms or company salary benchmark if applicable), and deadline ONLY if explicitly present or standard.
6. Set is_fresher_eligible=false if the role explicitly requires Ph.D. mandatory, 3+ years experience, or is strictly Senior/Lead/Manager/Principal level (unless it's an active faculty_pi lab inquiry).
7. Compute star_rating (1.0 to 5.0) combining institute/company quality, CV fit, pay slab strength, and realistic acceptance probability for an M.Sc. Bioinformatics fresher (non-NET).
8. Check dates carefully relative to TODAY ({today_str}): if the application deadline has already passed, set open_status='Expired'.

SOURCE METADATA:
- Source Name: {lead.source_name}
- Source Type: {lead.source_type}
- Track Hint: {lead.track_hint}
- Organization Hint: {lead.organization_hint}
- Location Hint: {lead.location_hint}
- Page Title: {lead.title}
- URL: {lead.source_url}
- Literally Extracted Email Candidates: {candidates}

RAW PAGE TEXT:
{lead.raw_text[:11000]}
"""

    def _heuristic_extract(self, lead: RawLead, candidates: list[str]) -> LLMExtractionResult:
        """Deterministic fallback extractor when running without Gemini API (--no-llm or quota fallback)."""
        text = lead.raw_text or ""
        low = f"{lead.title} {text}".lower()

        # Track classification
        if lead.track_hint in {"private_job", "govt_project", "faculty_pi"}:
            track = lead.track_hint
        elif any(tok in low for tok in ("aiims", "csir", "igib", "thsti", "nii", "rcb", "nipgr", "icmr", "jmi", "jnu", "amu", "iiit", "iit", "project associate", "icgeb")):
            track = "faculty_pi" if ("faculty" in low and "vacancy" not in low and "last date" not in low) else "govt_project"
        else:
            track = "private_job"

        # Organization & role
        organization = lead.organization_hint or lead.title.split("|")[0].split("-")[0].strip()[:80] or "Unknown Organization"
        role = lead.title[:120] if lead.title else "Bioinformatics / Research Position"

        # Contact person name heuristic (Professor / Dr. / HR)
        contact_name = ""
        prof_match = re.search(r"(?:Prof\.?|Professor|Dr\.?)\s+[A-Z][A-Za-z.\s]{2,40}", text)
        if prof_match:
            contact_name = " ".join(prof_match.group(0).split())

        # Phone/address snippet heuristic
        phone_match = re.search(r"(?:\+91[\s-]?)?(?:0\d{2,4}[\s-]?)?\d{7,10}", text)
        contact_phone = phone_match.group(0).strip() if phone_match else ""

        salary_text, est_monthly = _parse_salary_inr_heuristic(text)

        # NET / GATE check
        net_req = "Not Specified"
        if any(p in low for p in ("without net", "non-net", "non net", "net not mandatory", "desirable: net", "gate/net desirable")):
            net_req = "Preferred"
        elif any(p in low for p in ("must have qualified csir-net", "mandatory gate", "essential: csir-net", "net/gate qualified only", "valid gate/net score is mandatory")):
            net_req = "Mandatory"

        # Domain keyword matching against CV
        cv_terms = (
            "bioinformatics", "computational biology", "genomics", "clinical genomics",
            "antimicrobial resistance", "amr", "beta-lactamase", "escherichia coli",
            "ngs", "rna-seq", "structural biology", "alphafold", "homology", "docking",
            "python", "r programming", "sql", "life sciences consulting", "pharma analytics",
            "biocurator", "genome analyst", "project associate", "research associate",
        )
        matched = [t for t in cv_terms if t in low]
        is_relevant = len(matched) >= 1
        is_high_value_proj = track in {"govt_project", "faculty_pi"} and any(
            t in low for t in ("bioinformatics", "antimicrobial resistance", "amr", "genomics", "ngs", "computational biology", "structural biology", "alphafold")
        )
        base_score = min(90, 42 + len(matched) * 8)

        open_status = "Active Lab" if track == "faculty_pi" else "Uncertain"
        return LLMExtractionResult(
            track=track,
            organization=organization,
            department_or_lab="",
            role_or_research_area=role,
            contact_name=contact_name,
            contact_email=candidates[0] if candidates else "",
            contact_phone_or_address=contact_phone,
            location=lead.location_hint or ("India" if "india" in low else ""),
            salary_or_stipend=salary_text,
            estimated_monthly_inr=est_monthly,
            net_gate_required=net_req,
            deadline="Active Lab" if track == "faculty_pi" else "",
            open_status=open_status,
            is_relevant_to_cv=is_relevant,
            is_high_value_project=is_high_value_proj,
            base_fit_score=base_score if is_relevant else 15,
            fit_reason=f"Matched CV terms: {', '.join(matched[:6])}" if matched else "Low overlap with CV domain",
            key_requirements=", ".join(matched[:8]),
        )

    def process_lead(self, lead: RawLead) -> OpportunityRecord:
        """Extract, verify email, apply user calibration rules, and score a single RawLead."""
        candidates = list(
            dict.fromkeys(lead.candidate_emails + extract_emails_from_text(lead.raw_text))
        )

        # Fast quota saver: if NO verifiable email exists on the page at all, skip calling Gemini
        if not candidates:
            org = lead.organization_hint or lead.title[:80] or "Unknown"
            track = lead.track_hint if lead.track_hint in {"private_job", "govt_project", "faculty_pi"} else "private_job"
            return OpportunityRecord(
                dedupe_key=make_dedupe_key(org, lead.title),
                track=track,
                organization=org,
                role_or_research_area=lead.title[:140] or "Listing",
                location=lead.location_hint,
                source_name=lead.source_name,
                source_type=lead.source_type,
                source_url=lead.source_url,
                status="skipped_no_email",
                fit_score=0,
                fit_reason="No verifiable HR/PI email found on source page.",
            )

        # Extract structured fields via Gemini (with safe fallback on hard failure)
        if self.use_llm:
            prompt = self._build_extraction_prompt(lead, candidates)
            try:
                extracted = self._call_gemini_structured(prompt)
                # Respect Gemini free-tier 15 RPM limit cleanly (~4.1s pacing)
                time.sleep(4.1)
            except Exception as exc:
                logger.warning("Gemini extraction failed for %s (%s); using heuristic fallback", lead.source_url, exc)
                extracted = self._heuristic_extract(lead, candidates)
        else:
            extracted = self._heuristic_extract(lead, candidates)

        # Hard anti-hallucination email verification gate
        chosen_email = extracted.contact_email or (candidates[0] if candidates else "")
        is_verified, verified_email, email_note = verify_extracted_email(
            chosen_email,
            source_text=lead.raw_text,
            extracted_candidates=candidates,
            enable_mx_check=self.settings.enable_mx_check,
        )
        # If LLM chose an unverified address, try falling back to the first deterministically extracted candidate
        if not is_verified and candidates:
            for cand in candidates:
                ok, norm_c, note_c = verify_extracted_email(
                    cand,
                    source_text=lead.raw_text,
                    extracted_candidates=candidates,
                    enable_mx_check=self.settings.enable_mx_check,
                )
                if ok:
                    is_verified, verified_email, email_note = ok, norm_c, note_c
                    break

        north_tokens = self.settings.sources.get("north_india_locations", [])
        is_north = _detect_north_india(extracted.location or lead.location_hint, extracted.organization, north_tokens)

        # Deadline expiration check
        parsed_open_status, is_expired = _parse_deadline_status(extracted.deadline)
        final_open_status = "Expired" if (is_expired or extracted.open_status == "Expired") else (
            extracted.open_status if extracted.open_status != "Uncertain" else parsed_open_status
        )

        # Calibrated scoring adjustments
        score = int(extracted.base_fit_score)
        if is_north:
            score += 10  # North India priority boost
        if extracted.estimated_monthly_inr is not None:
            if extracted.estimated_monthly_inr >= 40000:
                score += 8
            elif extracted.estimated_monthly_inr >= self.settings.min_monthly_salary_inr:
                score += 4
        if extracted.net_gate_required == "No":
            score += 5
        elif extracted.net_gate_required == "Preferred":
            score -= 4
        if extracted.is_high_value_project and extracted.track in {"govt_project", "faculty_pi"}:
            score += 6
        score = max(0, min(100, score))

        # Calibrated 1.0 - 5.0 star rating
        raw_stars = float(extracted.star_rating or 0.0)
        if raw_stars <= 0.0:
            raw_stars = round(max(1.0, min(5.0, 1.0 + (score / 25.0))), 1)
        if is_north and raw_stars < 5.0:
            raw_stars = round(min(5.0, raw_stars + 0.2), 1)

        # Strict faculty/PI email sanity check: reject unrelated/generic footer emails when targeting a named professor
        if is_verified and extracted.track == "faculty_pi" and extracted.contact_name:
            local_part = verified_email.split("@")[0].lower()
            generic_fac_locals = {"info", "office", "admin", "hod", "dean", "director", "contact", "help", "support", "pr", "pro", "amupro", "registrar"}
            if local_part in generic_fac_locals:
                is_verified = False
                email_note = f"Generic institutional email '{verified_email}' rejected for individual professor '{extracted.contact_name}'"

        # Determine final status based on user's calibrated rules
        status: str = "shortlisted"
        reason = extracted.fit_reason

        # Check user-configured permanent exclusions (e.g., specific PIs/emails user opted out of)
        excluded_tokens = [t.lower() for t in self.settings.sources.get("excluded_contacts", [])]
        identity_blob = f"{verified_email} {extracted.contact_name} {extracted.organization}".lower()
        if any(tok and tok in identity_blob for tok in excluded_tokens):
            status = "skipped_irrelevant"
            reason = f"Excluded by user preference in config/sources.yaml. {reason}"
        elif not is_verified:
            status = "skipped_no_email"
            reason = f"Email verification failed: {email_note}"
        elif final_open_status == "Expired":
            status = "skipped_expired"
            reason = f"Application deadline passed ({extracted.deadline}). {reason}"
        elif not extracted.is_relevant_to_cv:
            status = "skipped_irrelevant"
        elif (not extracted.is_fresher_eligible) and extracted.track != "faculty_pi":
            status = "skipped_irrelevant"
            reason = f"Not fresher/entry-level M.Sc. eligible (requires Ph.D. or senior experience). {reason}"
        elif (not self.settings.has_net_gate) and extracted.net_gate_required == "Mandatory":
            status = "skipped_net_mandatory"
            reason = f"NET/GATE strictly mandatory. {reason}"
        elif (
            extracted.estimated_monthly_inr is not None
            and extracted.estimated_monthly_inr < self.settings.min_monthly_salary_inr
        ):
            # Apply the user's exact rule:
            # Avoid low-paying jobs (< 35k), EXCEPT keep high-value research projects!
            if (
                self.settings.keep_good_projects_below_floor
                and extracted.track in {"govt_project", "faculty_pi"}
                and extracted.is_high_value_project
            ):
                status = "shortlisted"
                reason = (
                    f"[Kept: High-Value Research Project despite stipend {extracted.salary_or_stipend}] {reason}"
                )
            else:
                status = "skipped_low_pay"
                reason = (
                    f"Stated pay (~Rs. {extracted.estimated_monthly_inr}/mo) below target floor "
                    f"(Rs. {self.settings.min_monthly_salary_inr}/mo). {reason}"
                )

        return OpportunityRecord(
            dedupe_key=make_dedupe_key(extracted.organization, extracted.role_or_research_area),
            track=extracted.track,
            organization=extracted.organization,
            department_or_lab=extracted.department_or_lab,
            role_or_research_area=extracted.role_or_research_area,
            contact_name=extracted.contact_name,
            contact_email=verified_email,
            contact_phone_or_address=extracted.contact_phone_or_address,
            location=extracted.location or lead.location_hint,
            is_north_india=is_north,
            salary_or_stipend=extracted.salary_or_stipend,
            pay_slab_notes=extracted.pay_slab_notes,
            estimated_monthly_inr=extracted.estimated_monthly_inr,
            net_gate_required=extracted.net_gate_required,
            deadline=extracted.deadline,
            open_status=final_open_status,
            is_high_value_project=extracted.is_high_value_project,
            fit_score=score,
            star_rating=raw_stars,
            fit_reason=reason,
            key_requirements=extracted.key_requirements,
            source_name=lead.source_name,
            source_type=lead.source_type,
            source_url=lead.source_url,
            status=status,  # type: ignore[arg-type]
            approval_status="PENDING",
        )
