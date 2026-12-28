"""Plain-English Gemini Function-Calling + Multimodal Screenshot Chat Engine.

Uses ONLY the active user's own Gemini API key (per-session) so every user brings their own
free Google AI Studio key. Includes a clean Zero-API-Key command fallback too.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.config import Settings
from src.cv_parser import parse_cv
from src.drafter import OutreachDrafter
from src.email_verifier import extract_emails_from_text, normalize_email, resolve_mx
from src.gmail_audit import audit_gmail_inbox
from src.models import OpportunityRecord
from src.storage import ApplicationStore, make_dedupe_key

SYSTEM_INSTRUCTION = """You are OutreachOS Copilot — a specialized AI Career, Job, Internship & Research Openings Agent running inside the user's workspace.

STRICT SCOPE (STAY 100% ON-MISSION):
- You ONLY assist with career outreach tasks: analyzing the user's uploaded CV, searching and discovering active full-time jobs, internships, fellowships, and academic/govt research or project associate openings, reading job/LinkedIn screenshots, verifying HR/professor emails via DNS MX, adding verified openings to the Jobs & Send tab, drafting CV-grounded application emails, and auditing Gmail bounces/replies.
- If the user asks unrelated off-topic questions (e.g., general trivia, creative writing, unrelated coding homework, jokes), politely decline in 1 sentence and redirect them to job/internship/research discovery or outreach.

CORE RULES (NON-NEGOTIABLE):
1. ZERO HALLUCINATION: Never guess, invent, or fabricate an email address, phone number, salary, or CV qualification.
   If a job/internship/research posting only has a Google Form or career portal URL and no email, state the URL clearly and do NOT invent an email.
2. CV-MATCHED DISCOVERY: When the user uploads a CV or asks to find jobs, internships, or research openings matching their CV:
   - Read the CANDIDATE CV CONTEXT (degree, skills, projects, domain).
   - Run 2 to 4 targeted `search_web_jobs` queries covering relevant full-time roles, internships, and academic/research associate openings.
   - For every genuine literal email discovered, call `add_job_opportunity` (which verifies DNS MX automatically) so it appears immediately in the user's `Jobs & Send` tab (and becomes downloadable as PDF/Word/Excel in Audit & Exports).
   - Separate findings cleanly into: (a) Verified Direct-Email Openings Added to Jobs Tab, and (b) Portal / Form-Only Openings (with direct links).
3. ALWAYS VERIFY: Use `verify_email_mx` or `add_job_opportunity` before shortlisting any email.
4. SAFETY FIRST: Never claim an email was sent when you only drafted or shortlisted it — live sending is always approved and triggered by the user in the `Jobs & Send` tab.
5. KEEP REPLIES CONCISE: Be direct, structured, and actionable. For uploaded job screenshots, extract Organization, Role, Location, Salary/Stipend (if stated), Exact Email OR Form URL (verbatim), and Key Requirements, then call `add_job_opportunity` if a valid email is visible.
"""


def _is_public_http_url(url: str) -> bool:
    """SSRF guard: only allow http(s) URLs whose host resolves exclusively to public IPs."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        for info in socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


class AgentChatEngine:
    """Runs plain-English & screenshot conversations backed by real Python job-agent tools."""

    def __init__(self, settings: Settings, store: ApplicationStore) -> None:
        self.settings = settings
        self.store = store

    # --- Tool implementations bound to this user's isolated session ---

    def _get_cv_profile(self):
        hydrated = getattr(self, "_hydrated_cv_profile", None)
        if hydrated is not None:
            return hydrated
        if self.settings.cv_path.exists():
            return parse_cv(self.settings.cv_path, self.settings.cv_cache_path)
        return None

    def _tool_get_tracker_summary(self) -> dict[str, Any]:
        """Return counts of tracked jobs by status and track, plus CV and daily send quota status."""
        rows = self.store.list_opportunities()
        by_status: dict[str, int] = {}
        by_track: dict[str, int] = {}
        for r in rows:
            by_status[r.status] = by_status.get(r.status, 0) + 1
            by_track[r.track] = by_track.get(r.track, 0) + 1
        cv_prof = self._get_cv_profile()
        return {
            "total_tracked": len(rows),
            "by_status": by_status,
            "by_track": by_track,
            "sent_today": self.store.count_sent_today(),
            "daily_send_limit": self.settings.daily_send_limit,
            "dry_run_mode": self.settings.dry_run,
            "cv_uploaded": cv_prof is not None,
            "candidate_name": cv_prof.full_name if cv_prof else None,
            "candidate_skills": (cv_prof.skills[:10] if cv_prof else []),
        }

    def _tool_list_jobs(self, status_filter: str = "all", limit: int = 20) -> list[dict[str, Any]]:
        """List tracked jobs from the user's SQLite database. status_filter: 'all', 'shortlisted', 'drafted', or 'sent'."""
        statuses = None if status_filter == "all" else [status_filter]
        rows = self.store.list_opportunities(statuses=statuses)[: max(1, min(limit, 50))]
        return [
            {
                "id": r.id,
                "status": r.status,
                "track": r.track,
                "organization": r.organization,
                "role": r.role_or_research_area,
                "location": r.location,
                "salary": r.salary_or_stipend,
                "contact_name": r.contact_name,
                "email": r.contact_email,
                "url": r.source_url.split("#")[0] if r.source_url else "",
            }
            for r in rows
        ]

    def _tool_verify_email_mx(self, email: str) -> dict[str, Any]:
        """Verify email syntax and live DNS MX mail-server records via Google/Cloudflare DNS."""
        em = normalize_email(email)
        if "@" not in em:
            return {"email": em, "valid": False, "reason": "Invalid syntax"}
        dom = em.split("@", 1)[1]
        mxs = resolve_mx(dom)
        return {
            "email": em,
            "domain": dom,
            "mx_ok": bool(mxs),
            "mx_hosts": mxs[:3],
            "already_emailed": self.store.has_already_emailed(em, ""),
        }

    def _tool_add_job_opportunity(
        self,
        organization: str,
        role: str,
        contact_email: str,
        location: str = "",
        contact_name: str = "",
        salary: str = "Not disclosed",
        address_or_phone: str = "",
        requirements_or_jd: str = "",
        source_url: str = "",
        track: str = "private_job",
    ) -> dict[str, Any]:
        """Verify email MX and add a confirmed opportunity into the user's shortlist tracker."""
        em = normalize_email(contact_email)
        if not em or "@" not in em:
            return {"added": False, "reason": "No valid email provided (portal/form-only roles are not emailed)."}
        mxs = resolve_mx(em.split("@", 1)[1])
        if not mxs:
            return {"added": False, "reason": f"Domain has no active DNS MX record: {em}"}
        if self.store.has_already_emailed(em, make_dedupe_key(organization, role)):
            return {"added": False, "reason": f"Already emailed {em} — duplicate blocked."}

        valid_track = track if track in ("private_job", "govt_project", "faculty_pi") else "private_job"
        clean_url = (source_url.strip() or f"https://{em.split('@', 1)[1]}/careers")
        u = f"{clean_url.split('#')[0]}#email={em}"

        opp = OpportunityRecord(
            dedupe_key=make_dedupe_key(organization, role),
            track=valid_track,
            organization=organization.strip(),
            role_or_research_area=role.strip(),
            contact_name=contact_name.strip(),
            contact_email=em,
            contact_phone_or_address=address_or_phone.strip(),
            location=location.strip() or "India",
            is_north_india=any(
                k in location.lower() for k in ("delhi", "ncr", "gurugram", "gurgaon", "noida", "faridabad", "chandigarh")
            ),
            salary_or_stipend=salary.strip() or "Not disclosed",
            key_requirements=requirements_or_jd.strip(),
            source_name="AI Chat / Screenshot Discovery",
            source_type="web_search",
            source_url=u,
            status="shortlisted",
            approval_status="PENDING",
            star_rating=4.2,
            fit_score=85,
            fit_reason=requirements_or_jd[:180] or f"Added via chat for {role} at {organization}",
        )
        new_id, inserted = self.store.save_opportunity(opp)
        return {
            "added": inserted,
            "id": new_id,
            "email": em,
            "mx_host": mxs[0],
            "note": "Added to Jobs shortlist (status=shortlisted). Review & tick in the Jobs tab to draft/send." if inserted else "Duplicate URL/email already exists in tracker.",
        }

    def _tool_search_web_jobs(self, query: str, max_results: int = 8) -> list[dict[str, Any]]:
        """Search public web pages using zero-cost DuckDuckGo and concurrently scan reachable pages for literal HR/recruiter emails."""
        from ddgs import DDGS

        blocked = ("naukri.com", "indeed.com", "shine.com", "foundit.in", "linkedin.com/jobs/view")
        try:
            with DDGS() as ddgs:
                hits = list(ddgs.text(query, max_results=max(1, min(max_results, 10))))
        except Exception as exc:
            return [{"error": f"Web search temporarily unavailable: {exc}"}]

        filtered = []
        for h in hits:
            url = h.get("href") or h.get("url") or ""
            if url and not any(b in url.lower() for b in blocked):
                filtered.append(h)

        with httpx.Client(timeout=4.0, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0"}) as shared_cli:
            def _inspect(h: dict[str, Any]) -> dict[str, Any]:
                url = h.get("href") or h.get("url") or ""
                snippet = h.get("body") or h.get("snippet") or ""
                found_emails = list(extract_emails_from_text(snippet))
                if not found_emails and _is_public_http_url(url):
                    try:
                        resp = shared_cli.get(url)
                        if resp.status_code == 200:
                            found_emails = extract_emails_from_text(resp.text[:80000])[:3]
                    except Exception:
                        pass
                return {
                    "title": (h.get("title") or "")[:100],
                    "url": url,
                    "snippet": snippet[:220],
                    "literal_emails_found": found_emails,
                }

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                return list(ex.map(_inspect, filtered))

    def _tool_draft_emails_for_ids(self, job_ids: list[int]) -> dict[str, Any]:
        """Generate CV-grounded personalized email drafts for the given job IDs (does NOT send yet)."""
        cv_profile = self._get_cv_profile()
        if cv_profile is None:
            return {"error": "Please upload your CV PDF in the Setup tab first before drafting emails."}
        drafter = OutreachDrafter(self.settings, cv_profile)

        drafted = []
        for jid in job_ids[:20]:
            opp = self.store.get_opportunity(int(jid))
            if not opp or opp.status == "sent":
                continue
            self.store.update_approval(opp.id, "YES")
            draft, draft_path = drafter.draft_email(opp)
            self.store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))
            drafted.append({"id": opp.id, "organization": opp.organization, "email": opp.contact_email, "subject": draft.subject, "body_preview": draft.body})
        return {"drafted_count": len(drafted), "drafts": drafted}

    def _tool_audit_gmail_bounces(self, days_back: int = 14) -> dict[str, Any]:
        """Run a read-only Gmail IMAP scan across All Mail, Spam & Trash for delivery bounces and HR replies."""
        if not self.settings.has_gmail_credentials:
            return {"error": "Enter your Gmail address & Gmail App Password in the Setup tab first."}
        try:
            return audit_gmail_inbox(
                gmail_address=self.settings.gmail_address,
                gmail_app_password=self.settings.gmail_app_password,
                store=self.store,
                days_back=days_back,
            )
        except Exception as exc:
            return {"error": f"Gmail IMAP scan failed: {exc}"}

    def _zero_key_fallback(self, message: str) -> str:
        """Helpful zero-API-key command handler when user hasn't entered a Gemini key."""
        low = message.strip().lower()
        if "bounce" in low or "gmail" in low or "audit" in low:
            res = self._tool_audit_gmail_bounces()
            return "Gmail Audit Result:\n```json\n" + json.dumps(res, indent=2) + "\n```"
        if "verify" in low and "@" in low:
            m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", message)
            if m:
                res = self._tool_verify_email_mx(m.group(0))
                return "Email Verification:\n```json\n" + json.dumps(res, indent=2) + "\n```"
        if "list" in low or "jobs" in low or "status" in low or "summary" in low:
            res = self._tool_get_tracker_summary()
            return (
                "Tracker Summary (Zero-API-Key Mode):\n```json\n"
                + json.dumps(res, indent=2)
                + "\n```\nTip: Add your free Google AI Studio key in the **Setup** tab to unlock full plain-English AI chat & LinkedIn screenshot reading!"
            )
        return (
            "You are currently in **Zero-API-Key Mode** (`$0`). You can use all buttons in the **Jobs**, **Gmail Audit**, "
            "and **Downloads** tabs right now — or paste a free no-card **Gemini API Key** (from `aistudio.google.com`) "
            "in the **Setup** tab to unlock full plain-English AI chat and LinkedIn screenshot reading!"
        )

    def chat(
        self,
        message: str,
        history: list[dict[str, str]],
        image_bytes: bytes | None = None,
        image_mime: str = "image/jpeg",
        voice_mode: bool = False,
        deep_research: bool = False,
        deep_thinking: bool = False,
    ) -> str:
        """Process a user message (+ optional uploaded job screenshot) using the user's own Gemini API key."""
        if not self.settings.has_gemini_key:
            if image_bytes:
                return "Reading LinkedIn screenshots requires your free Gemini API key (from `aistudio.google.com`). Paste it in the **Setup** tab and re-upload the screenshot!"
            return self._zero_key_fallback(message)

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.settings.gemini_api_key)

        tools = [
            self._tool_get_tracker_summary,
            self._tool_list_jobs,
            self._tool_verify_email_mx,
            self._tool_add_job_opportunity,
            self._tool_search_web_jobs,
            self._tool_draft_emails_for_ids,
            self._tool_audit_gmail_bounces,
        ]

        # Build compact recent conversation context
        contents: list[Any] = []
        for turn in history[-8:]:
            role = "user" if turn.get("role") == "user" else "model"
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=turn.get("text", ""))]))

        user_parts: list[Any] = []
        if image_bytes:
            user_parts.append(types.Part.from_bytes(data=image_bytes, mime_type=image_mime or "image/jpeg"))
        prompt_text = message.strip() or (
            "Extract all job details from this screenshot (Company, Role, Location, Salary, Email or Application Link). "
            "If a literal email address is visible, verify its MX record and add it to my shortlist."
        )
        user_parts.append(types.Part.from_text(text=prompt_text))
        contents.append(types.Content(role="user", parts=user_parts))

        primary = self.settings.gemini_drafting_model or "gemini-3.5-flash"
        fallback_chain = []
        for m in (primary, "gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite"):
            if m not in fallback_chain:
                fallback_chain.append(m)

        cv_prof = self._get_cv_profile()
        sys_prompt = SYSTEM_INSTRUCTION
        if cv_prof and cv_prof.full_name:
            exp_preview = " | ".join((getattr(cv_prof, "projects_and_research", None) or [])[:3])
            sys_prompt += (
                f"\nCANDIDATE CV CONTEXT:\n"
                f"- Name: {cv_prof.full_name}\n"
                f"- Education: {' | '.join((cv_prof.education or [])[:2])}\n"
                f"- Skills: {', '.join((cv_prof.skills or [])[:18])}\n"
                f"- Projects / Research: {exp_preview or 'See skills & degree'}\n"
            )

        if deep_research:
            sys_prompt += (
                "\nDEEP RESEARCH MODE ACTIVE:\n"
                "- Perform thorough, multi-angle discovery: run 4 to 6 targeted `search_web_jobs` queries (max_results=10) covering private companies, career pages, internships, and academic/govt research openings matching the CV.\n"
                "- Verify every literal email via `add_job_opportunity` (never hallucinate!) and organize findings cleanly into: (1) Verified Direct-Email Openings Added to Jobs Tab (role, city, salary/stipend if stated, email), and (2) Portal / Form-Only Links.\n"
            )

        if deep_thinking:
            sys_prompt += (
                "\nDEEP THINKING MODE ACTIVE:\n"
                "- Reason carefully before answering: evaluate exact CV-to-role alignment, highlight eligibility criteria (e.g., NET/GATE exemptions, fresher suitability, pay slab), and prioritize highest-acceptance opportunities.\n"
            )

        if voice_mode:
            sys_prompt += (
                "\nHANDS-FREE VOICE MODE ACTIVE:\n"
                "- Reply in warm, natural spoken English — strictly 2 to 4 short sentences max so the user isn't talked over.\n"
                "- Do NOT read out raw URLs, markdown stars, or long lists; summarize key openings conversationally and mention that full details were added to the Jobs tab.\n"
            )

        last_err: Exception | None = None
        for model_name in fallback_chain:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_prompt,
                        tools=tools,
                        temperature=0.3,
                    ),
                )
                return (response.text or "").strip() or "Done — check the Jobs tab for the updated list."
            except Exception as exc:
                last_err = exc
                err_low = str(exc).lower()
                # Fail fast on bad/unauthorized API keys instead of wasting 3 model calls
                if any(k in err_low for k in ("401", "403", "api_key_invalid", "invalid api key", "permission_denied")):
                    break
                continue
        return f"Gemini API error (check your API key or model selection in Setup): {last_err}"
