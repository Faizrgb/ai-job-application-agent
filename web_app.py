"""OutreachOS — Stateless FastAPI Web App for Vercel Free (Open SMTP 465/587) & Local PC / Termux.

Architecture highlights (v3.0 — Vercel Serverless + Local):
- 100% read-only filesystem safe (uses OS /tmp only — zero startup crashes on Vercel).
- 100% stateless backend: browser holds volatile keys in sessionStorage & CV/jobs in localStorage,
  so sessions NEVER disappear across Vercel cold starts and ZERO user secrets ever sit on a server.
- Fast 1-email-per-request /api/draft-one & /api/send-one endpoints (2s each, synchronous Gmail SMTP 465->587)
  driven by the browser's live progress bar, safe delay countdown, and instant Stop button — ZERO timeouts!
- Full feature set intact: CV PDF parser (unaltered raw bytes), Live Google AI Studio model dropdown,
  Sample Delivery Test (1-10 with Job Title/Topic), AI Copilot + LinkedIn Screenshot Vision + Web Discovery,
  DNS MX verification, fast batch-fetch Gmail IMAP Bounce/Reply Audit, and PDF/DOCX/XLSX downloads.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
import webbrowser
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from chat_engine import AgentChatEngine
from src.config import PROJECT_ROOT, Settings, load_settings
from src.cv_parser import parse_cv
from src.drafter import OutreachDrafter
from src.email_verifier import normalize_email, resolve_mx
from src.exporter import export_docx, export_excel, export_pdf
from src.gmail_audit import audit_gmail_inbox
from src.mailer import build_email_message, transmit_gmail_smtp
from src.models import CVProfile, OpportunityRecord
from src.storage import ApplicationStore, make_dedupe_key

IS_VERCEL = bool(os.getenv("VERCEL"))
LOCAL_MODE = os.getenv("LOCAL_MODE", "false").strip().lower() in ("1", "true", "yes")
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
TMP_ROOT = Path(tempfile.gettempdir()) / "outreachos_tmp"

MAX_CV_BYTES = 3 * 1024 * 1024  # 3 MB raw PDF -> ~4 MB base64 (safely under Vercel 4.5 MB limit)
MAX_CV_B64_CHARS = 4_200_000
MAX_BODY_CHARS = 20_000
MAX_FORM_JSON_CHARS = 1_000_000  # cap for jobs/history/cv JSON form fields on /api/chat
SINGLE_EMAIL_RE = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")

DEFAULT_GEMINI_MODELS = [
    {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash (Best for Deep Research & Job Search — Default)"},
    {"id": "gemini-3.5-pro", "label": "Gemini 3.5 Pro (Deep Thinking & Complex Reasoning)"},
    {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro (Deep Thinking Fallback)"},
    {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (Balanced Fallback)"},
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Ultra-Fast / Token Saver)"},
]

THINKING_MODEL_PRIORITY = (
    "gemini-3.5-pro",
    "gemini-2.5-pro",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
)


def _pick_best_thinking_model(models: list[dict[str, str]]) -> str:
    """Auto-select the strongest reasoning/thinking model present in the user's available models."""
    ids = [m["id"] for m in models]
    for pref in THINKING_MODEL_PRIORITY:
        if pref in ids:
            return pref
    for mid in ids:
        if "pro" in mid or "think" in mid:
            return mid
    return ids[0] if ids else "gemini-3.5-pro"


@lru_cache(maxsize=8)
def _load_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _load_base_sources() -> dict[str, Any]:
    try:
        return load_settings().sources
    except Exception:
        return {}


def _make_ephemeral_settings(
    ws: Path,
    *,
    gemini_api_key: str = "",
    gemini_model: str = "gemini-3.5-flash-lite",
    gmail_address: str = "",
    gmail_app_password: str = "",
    sender_name: str = "",
    dry_run: bool = True,
    daily_send_limit: int = 20,
) -> Settings:
    model = (gemini_model or "gemini-3.5-flash-lite").strip()
    st = Settings(
        project_root=ws,
        data_dir=ws / "data",
        drafts_dir=ws / "data" / "drafts",
        exports_dir=ws / "data" / "exports",
        logs_dir=ws / "logs",
        db_path=ws / "data" / "applications.db",
        cv_cache_path=ws / "data" / "cv_cache.json",
        review_xlsx_path=ws / "data" / "shortlist_for_review.xlsx",
        audit_csv_path=ws / "data" / "applications_log.csv",
        cv_path=ws / "CV.pdf",
        dry_run=dry_run,
        gemini_api_key=(gemini_api_key or "").strip(),
        gemini_extraction_model=model,
        gemini_drafting_model=model,
        gmail_address=(gmail_address or "").strip(),
        gmail_app_password=(gmail_app_password or "").replace(" ", "").strip(),
        sender_name=(sender_name or "").strip(),
        daily_send_limit=max(1, min(int(daily_send_limit or 20), 40)),
        sources=_load_base_sources(),
    )
    st.ensure_dirs()
    return st


def _profile_from_dict(raw: dict[str, Any] | None) -> CVProfile:
    data = raw if isinstance(raw, dict) else {}
    merged = {
        "sha256": str(data.get("sha256") or "stateless"),
        "full_name": str(data.get("full_name") or "Candidate"),
        "location": str(data.get("location") or ""),
        "phone": str(data.get("phone") or ""),
        "email": str(data.get("email") or ""),
        "linkedin": str(data.get("linkedin") or ""),
        "github": str(data.get("github") or ""),
        "summary": str(data.get("summary") or ""),
        "education": list(data.get("education") or []),
        "projects_and_research": list(data.get("projects_and_research") or data.get("projects") or []),
        "skills": list(data.get("skills") or []),
        "publications": list(data.get("publications") or []),
        "certifications": list(data.get("certifications") or []),
        "research_interests": list(data.get("research_interests") or []),
        "raw_text": str(data.get("raw_text") or ""),
    }
    return CVProfile.model_validate(merged)


def _format_smtp_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "535" in msg or "username and password not accepted" in low or "badcredentials" in low:
        return (
            "Gmail rejected the login (535). Make sure 2-Step Verification is ON and you pasted a "
            "16-character Gmail App Password (from myaccount.google.com/apppasswords), NOT your regular Gmail password."
        )
    if re.search(r"\[errno 101\]|unreachable|timed out", low):
        return f"SMTP connection failed ({msg[:140]}). Verify network/firewall allows ports 465 or 587."
    return msg[:220]


app = FastAPI(title="OutreachOS — AI Job Application Agent", version="3.0.0")
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------- REQUEST SCHEMAS ----------------

class ModelsPayload(BaseModel):
    gemini_api_key: str = ""
    selected: str = "gemini-3.5-flash"


class VerifyMxPayload(BaseModel):
    email: str


class DraftOnePayload(BaseModel):
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    cv_profile: dict[str, Any] = {}
    organization: str
    role: str
    contact_email: str = "hr@example.com"
    contact_name: str = ""
    location: str = "India"
    salary: str = "Not disclosed"
    requirements: str = ""
    track: str = "private_job"
    subject_prefix: str = ""
    is_followup: bool = False
    followup_number: int = 1
    previous_subject: str = ""


class SendOnePayload(BaseModel):
    gmail_address: str = ""
    gmail_app_password: str = ""
    sender_name: str = ""
    recipient_email: str
    subject: str
    body: str
    cv_b64: str = ""
    cv_filename: str = "CV.pdf"
    dry_run: bool = True


class AuditPayload(BaseModel):
    gmail_address: str
    gmail_app_password: str
    sent_emails: list[dict[str, Any]] = []
    days_back: int = 14


class ExportPayload(BaseModel):
    candidate_name: str = "Candidate"
    jobs: list[dict[str, Any]] = []


# ---------------- PAGES & HEALTH ----------------

@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": "3.0.0", "runtime": "vercel" if IS_VERCEL else "local"}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return _load_template("index.html")


@app.get("/guide", response_class=HTMLResponse)
def guide_page() -> str:
    return _load_template("guide.html")


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page() -> str:
    return """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Privacy Policy — OutreachOS</title>
<style>body{margin:0;background:#09090b;color:#e4e4e7;font-family:Inter,-apple-system,sans-serif;line-height:1.65;padding:32px 18px}
.wrap{max-width:740px;margin:0 auto;background:#131316;border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:28px}
h1,h2{color:#fff;letter-spacing:-.02em}a{color:#c4b5fd}</style></head>
<body><div class="wrap"><p><a href="/">&larr; Back to OutreachOS</a></p><h1>Privacy Policy</h1>
<p><strong>OutreachOS</strong> runs on a <strong>stateless server</strong> — zero user passwords, API keys, CVs, or jobs are stored in any server database or persistent disk.</p>
<ul><li>Your Gemini API Key and 16-char Gmail App Password live in your browser's <code>sessionStorage</code> (cleared when you close the tab or click <strong>Clear Session &amp; Keys</strong>) and are sent over HTTPS solely to execute your active request in transient serverless memory.</li>
<li>Your uploaded CV PDF and job shortlist stay locally inside your own browser's <code>localStorage</code>.</li>
<li>OutreachOS does not persist credentials or user files on the server after a request completes.</li></ul>
</div></body></html>"""


# ---------------- LIVE MODELS & CV PARSER ----------------

def _fetch_models_impl(api_key: str, selected: str) -> dict[str, Any]:
    models = list(DEFAULT_GEMINI_MODELS)
    live_fetched = False
    clean_key = (api_key or "").strip()

    if clean_key:
        try:
            from google import genai

            client = genai.Client(api_key=clean_key)
            fetched: list[dict[str, str]] = []
            seen: set[str] = set()
            for m in client.models.list():
                name = (getattr(m, "name", "") or "").replace("models/", "")
                actions = getattr(m, "supported_actions", None) or []
                if not name.startswith("gemini-"):
                    continue
                if any(
                    bad in name
                    for bad in ("embedding", "imagen", "-image", "nano-banana", "veo", "tts", "audio", "live", "aqa")
                ):
                    continue
                if actions and "generateContent" not in actions:
                    continue
                if name not in seen:
                    seen.add(name)
                    disp = getattr(m, "display_name", "") or name
                    fetched.append({"id": name, "label": f"{disp} ({name})"})
            if fetched:
                fetched.sort(key=lambda x: x["id"], reverse=True)
                models = fetched[:20]
                live_fetched = True
        except Exception:
            pass

    return {
        "live_fetched": live_fetched,
        "selected": selected or "gemini-3.5-flash",
        "best_thinking_model": _pick_best_thinking_model(models),
        "models": models,
    }


@app.get("/api/models")
def list_models_get() -> dict[str, Any]:
    return _fetch_models_impl("", "gemini-3.5-flash")


@app.post("/api/models")
def list_models_post(payload: ModelsPayload) -> dict[str, Any]:
    return _fetch_models_impl(payload.gemini_api_key, payload.selected)


@app.post("/api/parse-cv")
async def parse_cv_endpoint(file: UploadFile = File(...)) -> dict[str, Any]:
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a valid .pdf CV file.")
    raw = await file.read()
    if len(raw) > MAX_CV_BYTES:
        raise HTTPException(
            status_code=400,
            detail="CV PDF must be under 3.0 MB (Vercel serverless upload limit). Compress the PDF and retry.",
        )
    if not raw.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="File does not appear to be a valid PDF document.")

    safe_name = Path(file.filename).name
    ws = TMP_ROOT / f"cv_{uuid.uuid4().hex}"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        pdf_path = ws / safe_name
        pdf_path.write_bytes(raw)
        prof = parse_cv(pdf_path, ws / "cv_cache.json")
        cv_summary = {
            "filename": safe_name,
            "size_kb": round(len(raw) / 1024, 1),
            "full_name": prof.full_name,
            "education": prof.education[:2],
            "skills": prof.skills[:12],
        }
        return {
            "ok": True,
            "cv_summary": cv_summary,
            "cv_profile": prof.model_dump(),
            "cv_b64": base64.b64encode(raw).decode("ascii"),
            "filename": safe_name,
        }
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# ---------------- MX VERIFY, DRAFT & SEND (1 FAST CALL EACH) ----------------

@app.post("/api/verify-mx")
def verify_mx_endpoint(payload: VerifyMxPayload) -> dict[str, Any]:
    em = normalize_email(payload.email)
    if "@" not in em or "." not in em.split("@", 1)[1]:
        raise HTTPException(status_code=400, detail="Invalid email syntax.")
    mxs = resolve_mx(em.split("@", 1)[1])
    if not mxs:
        raise HTTPException(status_code=400, detail=f"Domain MX check failed for {em} — verify the domain first.")
    return {"ok": True, "email": em, "mx_host": mxs[0]}


@app.post("/api/draft-one")
def draft_one_endpoint(payload: DraftOnePayload) -> dict[str, Any]:
    """Fast zero-disk-I/O email drafter (uses Gemini or Zero-Key factual template)."""
    st = Settings(
        project_root=TMP_ROOT,
        data_dir=TMP_ROOT,
        drafts_dir=TMP_ROOT,
        exports_dir=TMP_ROOT,
        logs_dir=TMP_ROOT,
        db_path=TMP_ROOT / "noop.db",
        cv_cache_path=TMP_ROOT / "noop.json",
        cv_path=TMP_ROOT / "CV.pdf",
        gemini_api_key=(payload.gemini_api_key or "").strip(),
        gemini_extraction_model=(payload.gemini_model or "gemini-3.5-flash-lite").strip(),
        gemini_drafting_model=(payload.gemini_model or "gemini-3.5-flash-lite").strip(),
    )
    prof = _profile_from_dict(payload.cv_profile)
    drafter = OutreachDrafter(st, prof)
    opp = OpportunityRecord(
        dedupe_key=make_dedupe_key(payload.organization, payload.role),
        track=payload.track if payload.track in ("private_job", "govt_project", "faculty_pi") else "private_job",
        organization=payload.organization.strip(),
        role_or_research_area=payload.role.strip(),
        contact_name=payload.contact_name.strip(),
        contact_email=normalize_email(payload.contact_email) or "hr@example.com",
        location=payload.location.strip() or "India",
        salary_or_stipend=payload.salary.strip() or "Not disclosed",
        key_requirements=payload.requirements.strip(),
        source_url="https://outreachos.local/draft",
    )
    if payload.is_followup:
        draft = drafter.draft_followup(
            opp,
            followup_number=max(1, int(payload.followup_number or 1)),
            previous_subject=payload.previous_subject,
        )
    else:
        draft, _ = drafter.draft_email(opp, pace_seconds=0.0, save_file=False)
    subj = f"{payload.subject_prefix}{draft.subject}" if payload.subject_prefix else draft.subject
    return {"ok": True, "subject": subj, "body": draft.body}


@app.post("/api/send-one")
def send_one_endpoint(payload: SendOnePayload) -> dict[str, Any]:
    """Transmit ONE email synchronously with exact unaltered CV PDF bytes (fast ~2s call — Vercel safe!)."""
    recipient = normalize_email(payload.recipient_email)
    if not SINGLE_EMAIL_RE.fullmatch(recipient):
        raise HTTPException(status_code=400, detail="Enter a single valid recipient email address.")
    if len(payload.body) > MAX_BODY_CHARS or len(payload.cv_b64) > MAX_CV_B64_CHARS:
        raise HTTPException(status_code=413, detail="Email body or CV attachment too large.")

    if payload.dry_run:
        return {"ok": True, "dry_run": True, "recipient": recipient, "cv_attached": bool(payload.cv_b64)}

    addr = payload.gmail_address.strip()
    pwd = payload.gmail_app_password.replace(" ", "").strip()
    if not addr or not pwd or "xxxx" in pwd.lower():
        raise HTTPException(
            status_code=400,
            detail="Enter your Gmail Address + 16-character Gmail App Password in Step 2 first.",
        )

    cv_bytes: bytes | None = None
    if payload.cv_b64:
        try:
            cv_bytes = base64.b64decode(payload.cv_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="Corrupted CV attachment payload — please re-upload your CV PDF.")

    msg = build_email_message(
        sender_name=payload.sender_name.strip() or addr.split("@")[0],
        sender_email=addr,
        recipient_email=recipient,
        subject=payload.subject.strip() or "Job Application",
        body=payload.body,
        cv_bytes=cv_bytes,
        cv_filename=Path(payload.cv_filename or "CV.pdf").name,
    )
    try:
        transmit_gmail_smtp(gmail_address=addr, gmail_app_password=pwd, msg=msg, timeout=20)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Send failed: {_format_smtp_error(exc)}")

    return {"ok": True, "dry_run": False, "recipient": recipient, "cv_attached": bool(cv_bytes)}


# ---------------- AI COPILOT + SCREENSHOT VISION ----------------

@app.post("/api/chat")
async def chat_endpoint(
    message: str = Form(default=""),
    gemini_api_key: str = Form(default=""),
    gemini_model: str = Form(default="gemini-3.5-flash"),
    gmail_address: str = Form(default=""),
    gmail_app_password: str = Form(default=""),
    sender_name: str = Form(default=""),
    daily_send_limit: int = Form(default=20),
    dry_run: str = Form(default="true"),
    cv_profile_json: str = Form(default="{}"),
    jobs_json: str = Form(default="[]"),
    history_json: str = Form(default="[]"),
    voice_mode: str = Form(default="false"),
    deep_research: str = Form(default="false"),
    deep_thinking: str = Form(default="false"),
    screenshot: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    if max(len(cv_profile_json), len(jobs_json), len(history_json)) > MAX_FORM_JSON_CHARS:
        raise HTTPException(status_code=413, detail="Request payload too large.")
    ws = TMP_ROOT / f"chat_{uuid.uuid4().hex}"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        st = _make_ephemeral_settings(
            ws,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            gmail_address=gmail_address,
            gmail_app_password=gmail_app_password,
            sender_name=sender_name,
            dry_run=(dry_run.lower() in ("1", "true", "yes")),
            daily_send_limit=daily_send_limit,
        )
        # Hydrate cached CV profile so AgentChatEngine knows the candidate's real CV!
        try:
            cv_dict = json.loads(cv_profile_json or "{}")
        except Exception:
            cv_dict = {}

        store = ApplicationStore(st.db_path)
        try:
            existing_jobs = json.loads(jobs_json or "[]")
        except Exception:
            existing_jobs = []

        existing_emails: set[str] = set()
        for j in existing_jobs:
            em = normalize_email(str(j.get("email") or ""))
            if em:
                existing_emails.add(em)
            opp = OpportunityRecord(
                dedupe_key=make_dedupe_key(str(j.get("organization") or "Org"), str(j.get("role") or "Role")),
                track=str(j.get("track") or "private_job"),
                organization=str(j.get("organization") or "Org"),
                role_or_research_area=str(j.get("role") or "Role"),
                contact_name=str(j.get("contact_name") or ""),
                contact_email=em,
                contact_phone_or_address=str(j.get("address") or ""),
                location=str(j.get("location") or "India"),
                salary_or_stipend=str(j.get("salary") or "Not disclosed"),
                key_requirements=str(j.get("requirements") or ""),
                source_url=(str(j.get("url") or f"https://tracker.local/{uuid.uuid4().hex}").split("#")[0] + f"#email={em}"),
                status=str(j.get("status") or "shortlisted"),
                approval_status=str(j.get("approval_status") or "PENDING"),
                email_subject=str(j.get("subject") or ""),
                email_body=str(j.get("body") or ""),
            )
            store.save_opportunity(opp)

        try:
            history = json.loads(history_json or "[]")
        except Exception:
            history = []

        img_bytes = None
        img_mime = "image/jpeg"
        if screenshot and screenshot.filename:
            img_bytes = await screenshot.read()
            if len(img_bytes) > 3 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Screenshot image must be under 3 MB.")
            img_mime = screenshot.content_type or "image/jpeg"

        engine = AgentChatEngine(st, store)
        # Ensure chat_engine reads hydrated CV profile cleanly even when raw PDF isn't on disk
        if cv_dict and cv_dict.get("full_name"):
            engine._hydrated_cv_profile = _profile_from_dict(cv_dict)
        is_voice = voice_mode.strip().lower() in ("1", "true", "yes")
        is_deep_research = deep_research.strip().lower() in ("1", "true", "yes")
        is_deep_thinking = deep_thinking.strip().lower() in ("1", "true", "yes")
        reply = await run_in_threadpool(
            engine.chat,
            message,
            history[-16:],
            image_bytes=img_bytes,
            image_mime=img_mime,
            voice_mode=is_voice,
            deep_research=is_deep_research,
            deep_thinking=is_deep_thinking,
        )

        # Collect any brand-new verified opportunities added by Copilot tools
        added_jobs: list[dict[str, Any]] = []
        for r in store.list_opportunities():
            em = normalize_email(r.contact_email or "")
            if em and em not in existing_emails:
                existing_emails.add(em)
                added_jobs.append(
                    {
                        "status": r.status,
                        "approval_status": r.approval_status,
                        "track": r.track,
                        "organization": r.organization,
                        "role": r.role_or_research_area,
                        "location": r.location,
                        "salary": r.salary_or_stipend,
                        "contact_name": r.contact_name,
                        "email": em,
                        "address": r.contact_phone_or_address,
                        "requirements": r.key_requirements or r.fit_reason,
                        "url": r.source_url.split("#")[0] if r.source_url else "",
                        "subject": r.email_subject,
                        "body": r.email_body,
                    }
                )
        return {"reply": reply, "added_jobs": added_jobs}
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# ---------------- FAST GMAIL AUDIT & EXPORTS ----------------

@app.post("/api/gmail-audit")
def gmail_audit_endpoint(payload: AuditPayload) -> dict[str, Any]:
    if not payload.gmail_address.strip() or not payload.gmail_app_password.strip():
        raise HTTPException(
            status_code=400,
            detail="Enter your Gmail Address + 16-character Gmail App Password in Setup first.",
        )
    try:
        return audit_gmail_inbox(
            gmail_address=payload.gmail_address,
            gmail_app_password=payload.gmail_app_password,
            sent_emails=payload.sent_emails,
            days_back=payload.days_back,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gmail IMAP audit failed: {_format_smtp_error(exc)}")


@app.post("/api/export/{fmt}")
def export_report_endpoint(fmt: str, payload: ExportPayload) -> Response:
    ws = TMP_ROOT / f"exp_{uuid.uuid4().hex}"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        records: list[OpportunityRecord] = []
        for idx, j in enumerate(payload.jobs, start=1):
            records.append(
                OpportunityRecord(
                    id=int(j.get("id") or idx),
                    dedupe_key=make_dedupe_key(str(j.get("organization") or "Org"), str(j.get("role") or "Role")),
                    track=str(j.get("track") or "private_job"),
                    organization=str(j.get("organization") or ""),
                    role_or_research_area=str(j.get("role") or ""),
                    contact_name=str(j.get("contact_name") or ""),
                    contact_email=str(j.get("email") or ""),
                    contact_phone_or_address=str(j.get("address") or ""),
                    location=str(j.get("location") or "India"),
                    salary_or_stipend=str(j.get("salary") or "Not disclosed"),
                    key_requirements=str(j.get("requirements") or ""),
                    source_url=str(j.get("url") or ""),
                    status=str(j.get("status") or "shortlisted"),
                    approval_status=str(j.get("approval_status") or "PENDING"),
                    email_subject=str(j.get("subject") or ""),
                    email_body=str(j.get("body") or ""),
                    sent_at=str(j.get("sent_at") or ""),
                )
            )

        cand = payload.candidate_name.strip() or "Candidate"
        fmt_low = fmt.lower()
        if fmt_low == "xlsx":
            out = export_excel(records, ws / "Job_Applications_Report.xlsx")
            return Response(
                content=out.read_bytes(),
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": 'attachment; filename="Job_Applications_Report.xlsx"'},
            )
        if fmt_low == "docx":
            out = export_docx(records, ws / "Job_Applications_Report.docx", cand)
            return Response(
                content=out.read_bytes(),
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition": 'attachment; filename="Job_Applications_Report.docx"'},
            )
        if fmt_low == "pdf":
            out = export_pdf(records, ws / "Job_Applications_Report.pdf", cand)
            return Response(
                content=out.read_bytes(),
                media_type="application/pdf",
                headers={"Content-Disposition": 'attachment; filename="Job_Applications_Report.pdf"'},
            )
        raise HTTPException(status_code=400, detail="Format must be pdf, docx, or xlsx.")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def main() -> None:
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    host = "127.0.0.1" if LOCAL_MODE else "0.0.0.0"
    if LOCAL_MODE:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
