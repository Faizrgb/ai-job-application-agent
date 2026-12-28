"""CV-grounded tailored outreach email drafter using Gemini API (only for user-approved records)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.config import Settings
from src.cv_parser import format_profile_for_prompt
from src.extractor import TransientGeminiError, _is_transient_gemini_error
from src.logger import get_logger
from src.models import CVProfile, DraftedEmail, OpportunityRecord

logger = get_logger("drafter")


def _slugify(value: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value or "draft").strip("_").lower()
    return cleaned[:max_len] or "draft"


def format_email_body(body: str, cv_profile: CVProfile) -> str:
    """Ensure clean paragraph breaks and minimal professional signature (name only, no contact clutter)."""
    text = body.strip().replace("antimicrobialResistance", "antimicrobial resistance")

    # Always strip any trailing signature block and replace with clean minimal sign-off
    sig_match = re.search(r"\s*(Best regards|Warm regards|Sincerely|Kind regards|Regards),?[\s\S]*$", text, flags=re.I)
    main_part = text[: sig_match.start()].strip() if sig_match else text

    signature = f"Best regards,\n{cv_profile.full_name}"

    if main_part.count("\n") >= 2:
        # Normalize excessive blank lines while preserving clean paragraphs
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", main_part) if p.strip()]
        return "\n\n".join(paragraphs + [signature])

    greet_match = re.match(r"^(Dear [^,\n]+,)\s*(.*)$", main_part, flags=re.DOTALL)
    if greet_match:
        greeting = greet_match.group(1).strip()
        rest = greet_match.group(2).strip()
    else:
        greeting = ""
        rest = main_part

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", rest) if s.strip()]
    if len(sentences) >= 4:
        p1 = " ".join(sentences[:2])
        p2 = " ".join(sentences[2:])
        paragraphs = [p1, p2]
    elif len(sentences) >= 2:
        p1 = sentences[0]
        p2 = " ".join(sentences[1:])
        paragraphs = [p1, p2]
    else:
        paragraphs = [rest]

    parts = ([greeting] if greeting else []) + paragraphs + [signature]
    return "\n\n".join(p for p in parts if p)


class OutreachDrafter:
    """Drafts natural, concise, strictly CV-factual emails tailored to each approved opportunity."""

    def __init__(self, settings: Settings, cv_profile: CVProfile) -> None:
        self.settings = settings
        self.cv_profile = cv_profile
        self.profile_block = format_profile_for_prompt(cv_profile, has_net_gate=settings.has_net_gate)
        self._genai_client: Any = None
        self._genai_types: Any = None

        if settings.has_gemini_key:
            from google import genai
            from google.genai import types

            self._genai_client = genai.Client(
                api_key=settings.gemini_api_key,
                http_options=types.HttpOptions(timeout=15000),
            )
            self._genai_types = types

    @retry(
        retry=retry_if_exception_type(TransientGeminiError),
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2.0, min=4, max=45),
        reraise=True,
    )
    def _call_gemini_draft(self, prompt: str) -> DraftedEmail:
        try:
            response = self._genai_client.models.generate_content(
                model=self.settings.gemini_drafting_model,
                contents=prompt,
                config=self._genai_types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DraftedEmail,
                    temperature=0.4,
                ),
            )
            if getattr(response, "parsed", None) is not None:
                return response.parsed
            return DraftedEmail.model_validate_json(response.text)
        except Exception as exc:
            if _is_transient_gemini_error(exc):
                logger.warning("Gemini drafting rate-limited/transient error, backing off: %s", exc)
                raise TransientGeminiError(str(exc)) from exc
            raise

    def _build_draft_prompt(self, opp: OpportunityRecord) -> str:
        primary_edu = (
            self.cv_profile.education[0]
            if self.cv_profile.education
            else "their highest completed degree listed in the CV"
        )
        candidate_name = self.cv_profile.full_name or "Candidate"

        if opp.track == "faculty_pi":
            style_guidance = (
                "STYLE: Short, crisp, formal academic inquiry to a Professor / Principal Investigator. "
                "Address them by name if known (e.g., 'Dear Prof. X,' or 'Dear Dr. X,'), otherwise 'Dear Professor,'. "
                "Briefly mention your highest degree from the CV, connect ONLY the single most relevant focus from your "
                "background to their lab's work, and politely inquire about any Project Associate / Research Assistant openings."
            )
        elif opp.track == "govt_project":
            style_guidance = (
                "STYLE: Short, direct, polished application for an advertised research project position. "
                "Address the contact person by name if known; otherwise use 'Dear Selection Committee,' or 'Dear Recruitment Team,'. "
                "Keep it to the point in 2 short paragraphs: (1) Clearly state the exact role/project and your highest degree; "
                "(2) Highlight ONLY the single most directly relevant research/technical fit (let the attached CV cover the rest), "
                "note that your CV is attached for review, and express availability for an interview."
            )
        else:
            style_guidance = (
                "STYLE: Short, sharp, executive-professional application to HR / Recruiting at a private company. "
                "State the exact role, mention your highest relevant degree from the CV, connect ONLY your most role-relevant "
                "experience in 1-2 concise sentences (let the attached CV cover the rest), and express availability for an interview."
            )

        return f"""Write a short, polished, to-the-point application email tailored specifically to the opportunity below.

CANDIDATE PROFILE (FACTUAL SOURCE OF TRUTH — NEVER FABRICATE):
- Name: {candidate_name}
- Highest Education: {primary_edu}
- Full CV reference (ONLY pick the single most role-relevant detail — do NOT dump multiple skills/projects):
{self.profile_block}

TARGET OPPORTUNITY:
- Track: {opp.track}
- Organization: {opp.organization}
- Department / Lab: {opp.department_or_lab or 'Not specified'}
- Role / Research Focus: {opp.role_or_research_area}
- Contact Person Name: {opp.contact_name or 'Not specified'}
- Contact Email: {opp.contact_email}
- Location: {opp.location}
- Key Requirements / Context: {opp.key_requirements or opp.fit_reason}

{style_guidance}

STRICT RULES (MUST FOLLOW ALL):
1. STRICT FACTUAL ACCURACY: Use ONLY facts explicitly present in the candidate's CV. Never fabricate qualifications, degrees, experience, or test scores. Refer to completed degrees accurately as a graduate (NEVER write "student" or "currently pursuing" unless the CV explicitly states "pursuing" or "expected").
2. CONCISE & FOCUSED: Keep the email strictly focused (75 to 115 words total, excluding sign-off). Mention ONLY 1 concise role-relevant highlight tailored specifically to this position — do NOT dump a long list of tools or unrelated projects since the CV is already attached.
3. NO CONTACT CLUTTER: Do NOT include phone number, email address, GitHub link, or LinkedIn link in the body or signature (they are already on the CV).
4. NO PLACEHOLDERS: Never use bracketed placeholders like [Date] or [Name].
5. Use plain text with clean blank lines between paragraphs (2 short paragraphs total). Naturally mention that your CV is attached for review (do NOT write the raw PDF filename).
6. End with ONLY this exact minimal signature (nothing below the name):
   Best regards,
   {candidate_name}
"""

    def _template_fallback_draft(self, opp: OpportunityRecord) -> DraftedEmail:
        """Clean, strictly factual fallback template if no Gemini API key is configured (Zero-API-Key Mode)."""
        candidate_name = self.cv_profile.full_name or "Candidate"
        primary_edu = (
            self.cv_profile.education[0]
            if self.cv_profile.education
            else "my graduate studies"
        )
        top_skill = (
            ", ".join(self.cv_profile.skills[:4])
            if self.cv_profile.skills
            else "relevant analytical and technical skills"
        )
        greeting = f"Dear {opp.contact_name}," if opp.contact_name else (
            "Dear Professor," if opp.track == "faculty_pi" else "Dear Hiring Team,"
        )
        if opp.track == "faculty_pi":
            subject = f"Research Position Inquiry - {opp.organization} - {candidate_name}"
            p1 = (
                f"With a background in {primary_edu}, I am writing to inquire about any "
                f"Research Associate or Project Assistant openings in your group at {opp.organization}."
            )
            p2 = (
                f"My hands-on experience in {top_skill} aligns closely with your work on {opp.role_or_research_area}. "
                "I have attached my CV for your review and would welcome the opportunity to discuss how I can contribute."
            )
        else:
            subject = f"Application for {opp.role_or_research_area} - {candidate_name}"
            p1 = (
                f"I am writing to apply for the {opp.role_or_research_area} position at {opp.organization}. "
                f"My academic background includes {primary_edu}."
            )
            p2 = (
                f"My hands-on experience in {top_skill} aligns well with this role. "
                "I have attached my CV for your review and would welcome the opportunity to discuss my suitability in an interview."
            )

        body = f"{greeting}\n\n{p1}\n\n{p2}\n\nBest regards,\n{candidate_name}"
        return DraftedEmail(subject=subject, body=body)

    def _build_followup_prompt(self, opp: OpportunityRecord, followup_number: int = 1, previous_subject: str = "") -> str:
        candidate_name = self.cv_profile.full_name or "Candidate"
        primary_edu = (
            self.cv_profile.education[0]
            if self.cv_profile.education
            else "their highest degree listed in the CV"
        )
        return f"""Write a very short, polite, professional follow-up email (#{followup_number}) to check in on a previous application.

CANDIDATE:
- Name: {candidate_name}
- Education: {primary_edu}

OPPORTUNITY:
- Organization: {opp.organization}
- Role: {opp.role_or_research_area}
- Contact Name: {opp.contact_name or 'Hiring Team'}
- Previous Subject: {previous_subject or f'Application for {opp.role_or_research_area}'}

STRICT RULES:
1. Keep it super concise (45 to 70 words max, excluding sign-off).
2. Politely reference the earlier application, reaffirm genuine interest in the {opp.role_or_research_area} role at {opp.organization}, and mention that the CV is re-attached for convenience.
3. Sound warm, respectful, and never pushy. No phone/email/links in body or signature. No bracketed placeholders.
4. Subject should start with "Follow-up: ".
5. End with ONLY:
   Best regards,
   {candidate_name}
"""

    def draft_followup(
        self,
        opp: OpportunityRecord,
        *,
        followup_number: int = 1,
        previous_subject: str = "",
    ) -> DraftedEmail:
        """Draft a short, polite follow-up email for an already-sent application."""
        candidate_name = self.cv_profile.full_name or "Candidate"
        if self._genai_client is not None:
            try:
                draft = self._call_gemini_draft(
                    self._build_followup_prompt(opp, followup_number=followup_number, previous_subject=previous_subject)
                )
                return DraftedEmail(
                    subject=draft.subject.strip(),
                    body=format_email_body(draft.body, self.cv_profile),
                )
            except Exception as exc:
                logger.warning("Gemini follow-up draft failed (%s); using clean fallback", exc)

        base_subj = (previous_subject or f"Application for {opp.role_or_research_area} - {candidate_name}").strip()
        subj = base_subj if base_subj.lower().startswith("follow-up:") else f"Follow-up: {base_subj}"
        greeting = f"Dear {opp.contact_name}," if opp.contact_name else "Dear Hiring Team,"
        body = (
            f"{greeting}\n\n"
            f"I hope you are doing well. I am writing to gently follow up on my earlier application for the "
            f"{opp.role_or_research_area} position at {opp.organization}.\n\n"
            f"I remain very interested in contributing to your team and have re-attached my CV for your convenience. "
            f"I would be glad to share any additional details or connect at your earliest convenience.\n\n"
            f"Best regards,\n{candidate_name}"
        )
        return DraftedEmail(subject=subj, body=body)

    def draft_email(self, opp: OpportunityRecord, *, pace_seconds: float = 0.0, save_file: bool = True) -> tuple[DraftedEmail, Path]:
        """Generate a tailored email for an approved opportunity and save a human-readable preview file."""
        if self._genai_client is not None:
            try:
                draft = self._call_gemini_draft(self._build_draft_prompt(opp))
                if pace_seconds > 0:
                    time.sleep(pace_seconds)
            except Exception as exc:
                logger.warning("Gemini drafting failed for id=%s (%s); using factual fallback", opp.id, exc)
                draft = self._template_fallback_draft(opp)
        else:
            draft = self._template_fallback_draft(opp)

        draft = DraftedEmail(
            subject=draft.subject.strip(),
            body=format_email_body(draft.body, self.cv_profile),
        )

        fname = f"{opp.id or 0:04d}_{opp.track}_{_slugify(opp.organization)}.txt"
        draft_path = self.settings.drafts_dir / fname
        if not save_file:
            return draft, draft_path

        self.settings.drafts_dir.mkdir(parents=True, exist_ok=True)

        preview = (
            f"=====================================================================\n"
            f"RECORD ID     : {opp.id}\n"
            f"TRACK         : {opp.track}\n"
            f"TO            : {opp.contact_name + ' <' + opp.contact_email + '>' if opp.contact_name else opp.contact_email}\n"
            f"ORGANIZATION  : {opp.organization}\n"
            f"ROLE / TOPIC  : {opp.role_or_research_area}\n"
            f"SALARY/STIPEND: {opp.salary_or_stipend}\n"
            f"SOURCE URL    : {opp.source_url}\n"
            f"ATTACHMENT    : {self.settings.cv_path.name} (unaltered)\n"
            f"=====================================================================\n"
            f"SUBJECT: {draft.subject}\n"
            f"---------------------------------------------------------------------\n\n"
            f"{draft.body}\n"
        )
        draft_path.write_text(preview, encoding="utf-8")
        return draft, draft_path
