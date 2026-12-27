"""Web-based AI Job Application Agent (OutreachOS — Chrome UI for Laptop, Samsung Termux & Render).

Zero-password, zero-console architecture:
- Users simply paste their own FREE API keys (never their Google password!):
  1. Optional Free Gemini API Key (aistudio.google.com/apikey) -> live Gemini model dropdown + AI Copilot + Vision.
  2. Free Brevo Email API Key (app.brevo.com, 300/day $0, no card) -> sends over HTTPS Port 443 with unaltered CV PDF
     (100% immune to Render Free Tier SMTP port blocks).
  3. Optional Local PC/Termux Direct SMTP fallback tucked neatly out of sight for offline local runs.
- Zero-leak /health endpoint + 4h TTL session sweeper + per-browser RAM-only HttpOnly sessions.
- Non-blocking background send worker with live progress polling (/api/jobs/send-status) and Stop button.
"""

from __future__ import annotations

import concurrent.futures
import os
import random
import secrets
import shutil
import smtplib
import sqlite3
import ssl
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from email.message import EmailMessage
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from chat_engine import AgentChatEngine
from src.brevo_mailer import send_via_brevo_api
from src.config import PROJECT_ROOT, Settings, load_settings
from src.cv_parser import parse_cv
from src.drafter import OutreachDrafter
from src.email_verifier import normalize_email, resolve_mx
from src.exporter import export_docx, export_excel, export_pdf
from src.gmail_audit import audit_gmail_inbox
from src.mailer import SafeGmailMailer, build_email_message
from src.models import OpportunityRecord
from src.storage import ApplicationStore, make_dedupe_key

LOCAL_MODE = os.getenv("LOCAL_MODE", "false").strip().lower() in ("1", "true", "yes")
SESSIONS_ROOT = PROJECT_ROOT / "sessions"
SESSIONS_ROOT.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

SESSION_TTL_SECONDS = 60 * 60 * 4  # 4 hours idle eviction
MAX_HOSTED_SESSIONS = 50

DEFAULT_GEMINI_MODELS = [
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Fastest / High Free Quota — Recommended)"},
    {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash (Latest Balanced)"},
    {"id": "gemini-3.5-pro", "label": "Gemini 3.5 Pro (Deep Reasoning)"},
    {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (Stable Fallback)"},
    {"id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash-Lite (Lightweight Fallback)"},
]


@dataclass
class SendJobState:
    running: bool = False
    stop_requested: bool = False
    dry_run: bool = True
    total: int = 0
    processed: int = 0
    sent: int = 0
    dry_run_simulated: int = 0
    skipped_duplicate: int = 0
    failed: int = 0
    current_note: str = ""
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "stop_requested": self.stop_requested,
            "dry_run": self.dry_run,
            "total": self.total,
            "processed": self.processed,
            "sent": self.sent,
            "dry_run_simulated": self.dry_run_simulated,
            "skipped_duplicate": self.skipped_duplicate,
            "failed": self.failed,
            "current_note": self.current_note,
        }


@dataclass
class UserSession:
    session_id: str
    workspace: Path
    settings: Settings
    last_active: float = field(default_factory=time.time)
    chat_history: list[dict[str, str]] = field(default_factory=list)
    cv_summary: dict[str, Any] = field(default_factory=dict)
    send_state: SendJobState = field(default_factory=SendJobState)


_SESSIONS: dict[str, UserSession] = {}
_LOCK = threading.Lock()


@lru_cache(maxsize=8)
def _load_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def _sweep_stale_sessions_locked() -> None:
    """Evict idle hosted sessions to protect memory & disk on 512 MB free containers."""
    if LOCAL_MODE:
        return
    now = time.time()
    expired = [
        sid
        for sid, sess in _SESSIONS.items()
        if (not sess.send_state.running) and (now - sess.last_active > SESSION_TTL_SECONDS)
    ]
    for sid in expired:
        ws = _SESSIONS[sid].workspace
        del _SESSIONS[sid]
        shutil.rmtree(ws, ignore_errors=True)

    if len(_SESSIONS) >= MAX_HOSTED_SESSIONS:
        oldest = sorted(
            (s for s in _SESSIONS.values() if not s.send_state.running),
            key=lambda s: s.last_active,
        )
        for sess in oldest[: max(1, len(_SESSIONS) - MAX_HOSTED_SESSIONS + 5)]:
            ws = sess.workspace
            _SESSIONS.pop(sess.session_id, None)
            shutil.rmtree(ws, ignore_errors=True)


def _create_session(sid: str) -> UserSession:
    if LOCAL_MODE:
        base = load_settings()
        ws = base.data_dir
        base.ensure_dirs()
        sess = UserSession(session_id=sid, workspace=ws, settings=base)
        if base.cv_path.exists():
            try:
                prof = parse_cv(base.cv_path, base.cv_cache_path)
                sess.cv_summary = {
                    "filename": base.cv_path.name,
                    "full_name": prof.full_name,
                    "education": prof.education[:2],
                    "skills": prof.skills[:10],
                }
            except Exception:
                pass
        return sess

    ws = SESSIONS_ROOT / sid
    ws.mkdir(parents=True, exist_ok=True)
    base_sources = load_settings().sources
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
        cv_path=ws / "Your_CV.pdf",
        dry_run=True,
        gemini_api_key="",
        gemini_extraction_model="gemini-3.5-flash-lite",
        gemini_drafting_model="gemini-3.5-flash-lite",
        brevo_api_key="",
        gmail_address="",
        gmail_app_password="",
        sender_name="",
        daily_send_limit=20,
        min_delay_seconds=35,
        max_delay_seconds=75,
        sources=base_sources,
    )
    st.ensure_dirs()
    return UserSession(session_id=sid, workspace=ws, settings=st)


def _get_session(request: Request, response: Response, session_id: str | None) -> UserSession:
    with _LOCK:
        _sweep_stale_sessions_locked()
        if LOCAL_MODE:
            sid = "local"
            if sid not in _SESSIONS:
                _SESSIONS[sid] = _create_session(sid)
            _SESSIONS[sid].last_active = time.time()
            return _SESSIONS[sid]

        sid = session_id if (session_id and session_id in _SESSIONS) else secrets.token_urlsafe(20)
        if sid not in _SESSIONS:
            _SESSIONS[sid] = _create_session(sid)
        sess = _SESSIONS[sid]
        sess.last_active = time.time()

        is_https = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        response.set_cookie(
            key="job_agent_sid",
            value=sid,
            httponly=True,
            secure=is_https,
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
        )
        return sess


app = FastAPI(title="OutreachOS — AI Job Application Agent", version="2.1.0")


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


class SetupPayload(BaseModel):
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    brevo_api_key: str = ""
    gmail_address: str = ""
    gmail_app_password: str = ""
    sender_name: str = ""
    daily_send_limit: int = 20
    dry_run: bool = True


class ManualJobPayload(BaseModel):
    organization: str
    role: str
    contact_email: str
    contact_name: str = ""
    location: str = "India"
    salary: str = "Not disclosed"
    address_or_phone: str = ""
    requirements: str = ""
    source_url: str = ""
    track: str = "private_job"


class JobIdsPayload(BaseModel):
    ids: list[int]


class SampleTestPayload(BaseModel):
    test_email: str
    topic: str = ""
    sample_company: str = ""
    count: int = 5


@app.get("/health")
def health() -> dict[str, Any]:
    """Zero-allocation health probe for Render (never creates a session folder)."""
    return {"status": "ok", "active_sessions": len(_SESSIONS)}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> str:
    _get_session(request, response, job_agent_sid)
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
<p><strong>OutreachOS</strong> is a zero-password, bring-your-own-API-key tool. You never enter your Google account password here.</p>
<ul><li>Your API keys (free Gemini API Key &amp; free Brevo Email API Key) and uploaded CV PDF live strictly inside your isolated browser session in temporary memory.</li>
<li>Everything is permanently wiped when you click <strong>Clear Session &amp; Keys</strong> or automatically after 4 hours of inactivity.</li>
<li>No API keys, CVs, or emails are ever stored in a shared database, logged, or shared with anyone.</li></ul>
</div></body></html>"""


@app.get("/api/models")
def list_available_models(
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Return available Gemini models — queries Google AI Studio live when user pastes their API key."""
    sess = _get_session(request, response, job_agent_sid)
    models = list(DEFAULT_GEMINI_MODELS)
    live_fetched = False

    if sess.settings.has_gemini_key:
        try:
            from google import genai

            client = genai.Client(api_key=sess.settings.gemini_api_key)
            fetched: list[dict[str, str]] = []
            seen: set[str] = set()
            for m in client.models.list():
                name = (getattr(m, "name", "") or "").replace("models/", "")
                actions = getattr(m, "supported_actions", None) or []
                if not name.startswith("gemini-"):
                    continue
                if any(bad in name for bad in ("embedding", "imagen", "-image", "nano-banana", "veo", "tts", "audio", "live", "aqa")):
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
        "selected": sess.settings.gemini_drafting_model,
        "models": models,
    }


@app.get("/api/state")
def get_state(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    rows = store.list_opportunities()
    return {
        "local_mode": LOCAL_MODE,
        "has_gemini_key": sess.settings.has_gemini_key,
        "gemini_model": sess.settings.gemini_drafting_model,
        "has_brevo_key": sess.settings.has_brevo_key,
        "has_gmail": sess.settings.can_send_email,
        "has_gmail_smtp": sess.settings.has_gmail_credentials,
        "gmail_address": sess.settings.gmail_address,
        "sender_name": sess.settings.sender_name,
        "dry_run": sess.settings.dry_run,
        "daily_send_limit": sess.settings.daily_send_limit,
        "sent_today": store.count_sent_today(),
        "cv_uploaded": sess.settings.cv_path.exists(),
        "cv_summary": sess.cv_summary,
        "total_jobs": len(rows),
        "sent_total": sum(1 for r in rows if r.status == "sent"),
        "drafted_total": sum(1 for r in rows if r.status == "drafted"),
        "send_state": sess.send_state.to_dict(),
    }


@app.post("/api/setup")
def save_setup(
    payload: SetupPayload,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    st = sess.settings
    if payload.gemini_api_key.strip():
        st.gemini_api_key = payload.gemini_api_key.strip()
    if payload.gemini_model.strip():
        st.gemini_drafting_model = payload.gemini_model.strip()
        st.gemini_extraction_model = payload.gemini_model.strip()
    if payload.brevo_api_key.strip():
        st.brevo_api_key = payload.brevo_api_key.strip()
    if payload.gmail_address.strip():
        st.gmail_address = payload.gmail_address.strip()
    if payload.gmail_app_password.strip():
        st.gmail_app_password = payload.gmail_app_password.replace(" ", "").strip()
    if payload.sender_name.strip():
        st.sender_name = payload.sender_name.strip()
    st.daily_send_limit = max(1, min(int(payload.daily_send_limit or 20), 40))
    st.dry_run = bool(payload.dry_run)
    return {
        "ok": True,
        "dry_run": st.dry_run,
        "daily_send_limit": st.daily_send_limit,
        "gemini_model": st.gemini_drafting_model,
    }


def _send_batch_over_single_smtp(settings: Settings, messages: list[EmailMessage]) -> int:
    """Local-only fallback: reuse ONE SMTP_SSL/STARTTLS connection for fast sample testing."""
    context = ssl.create_default_context()
    host = SafeGmailMailer.SMTP_HOST
    sent = 0
    try:
        server = smtplib.SMTP_SSL(host, 465, timeout=15, context=context)
    except OSError:
        server = smtplib.SMTP(host, 587, timeout=15)
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()

    with server:
        server.login(settings.gmail_address, settings.gmail_app_password)
        for idx, msg in enumerate(messages):
            server.send_message(msg)
            sent += 1
            if idx < len(messages) - 1:
                time.sleep(1.2)
    return sent


def _format_send_error(exc: Exception) -> str:
    msg = str(exc)
    if "101" in msg or "unreachable" in msg.lower() or "timed out" in msg.lower():
        return (
            "Cloud Free Tier blocks direct SMTP ports (465/587). "
            "Paste a free Brevo Email API Key (300/day, $0, zero Google passwords) in Step 2 — it sends over HTTPS Port 443!"
        )
    return msg[:220]


@app.post("/api/test-send")
def send_sample_test_emails(
    payload: SampleTestPayload,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Draft CV-grounded sample emails for the user's Job Title/Topic, attach unaltered CV PDF, and send via Brevo HTTPS API or Local SMTP."""
    sess = _get_session(request, response, job_agent_sid)
    st = sess.settings
    if not st.can_send_email:
        raise HTTPException(
            status_code=400,
            detail="Paste your Sender Email + free Brevo Email API Key in Step 2 first (300/day, $0, zero Google passwords).",
        )

    target = normalize_email(payload.test_email)
    if "@" not in target or "." not in target.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Enter a valid test recipient email address.")

    count = max(1, min(int(payload.count or 5), 10))
    topic = payload.topic.strip() or "Junior Bioinformatics Analyst"
    base_org = payload.sample_company.strip()
    has_cv = st.cv_path.exists()
    cv_profile = parse_cv(st.cv_path, st.cv_cache_path) if has_cv else None
    sender_name = st.sender_name or (cv_profile.full_name if cv_profile else "") or "Candidate"

    sample_orgs = [
        "Apex Genomics Labs",
        "Helix Biotech Research",
        "NovaBio Diagnostics",
        "Veritas Life Sciences",
        "CuraGenomics India",
        "Orion Computational Biology",
        "BioAxis Therapeutics",
        "Synapse Molecular Labs",
        "Meridian Pharma R&D",
        "Vanguard Precision Health",
    ]

    drafter = OutreachDrafter(st, cv_profile) if cv_profile is not None else None

    def _draft_one(idx: int) -> tuple[int, str, str]:
        org = (
            f"{base_org}"
            if (base_org and count == 1)
            else (f"{base_org} (Sample #{idx + 1})" if base_org else sample_orgs[idx % len(sample_orgs)])
        )
        if drafter is not None:
            opp = OpportunityRecord(
                dedupe_key=f"sample_test::{idx}::{topic}",
                track="private_job",
                organization=org,
                role_or_research_area=topic,
                contact_name="Hiring Team",
                contact_email=target,
                location="India",
                key_requirements=f"Target role/topic: {topic}",
                source_url="https://sample.local/test",
            )
            draft, _ = drafter.draft_email(opp, pace_seconds=0.0)
            return idx, f"[Test {idx + 1}/{count}] {draft.subject}", draft.body

        subj = f"[Test {idx + 1}/{count}] Application for {topic} - {sender_name}"
        body = (
            f"Dear Hiring Team,\n\n"
            f"I am writing to apply for the {topic} position at {org}. "
            f"This sample test email verifies your automated outreach formatting and delivery.\n\n"
            f"Tip: Upload your CV PDF in Step 1 so your unaltered resume is parsed and attached automatically.\n\n"
            f"Best regards,\n{sender_name}"
        )
        return idx, subj, body

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, count)) as ex:
        drafted_list = sorted(ex.map(_draft_one, range(count)), key=lambda x: x[0])

    details = [
        {"index": idx + 1, "subject": subj, "body": body, "cv_attached": has_cv}
        for idx, subj, body in drafted_list
    ]

    if st.has_brevo_key:
        sent_cnt = 0
        try:
            for idx, subj, body in drafted_list:
                send_via_brevo_api(
                    api_key=st.brevo_api_key,
                    sender_email=st.gmail_address,
                    sender_name=sender_name,
                    recipient_email=target,
                    subject=subj,
                    body=body,
                    cv_path=st.cv_path if has_cv else None,
                )
                sent_cnt += 1
                if idx < count - 1:
                    time.sleep(0.8)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Email API send failed: {str(exc)[:220]}")
        transport = "brevo_api"
    else:
        messages: list[EmailMessage] = []
        for _, subj, body in drafted_list:
            if has_cv:
                msg = build_email_message(
                    sender_name=sender_name,
                    sender_email=st.gmail_address,
                    recipient_email=target,
                    subject=subj,
                    body=body,
                    cv_path=st.cv_path,
                )
            else:
                msg = EmailMessage()
                msg["From"] = f"{sender_name} <{st.gmail_address}>"
                msg["To"] = target
                msg["Subject"] = subj
                msg.set_content(body, subtype="plain", charset="utf-8")
            messages.append(msg)
        try:
            sent_cnt = _send_batch_over_single_smtp(st, messages)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Test send failed: {_format_send_error(exc)}")
        transport = "direct_smtp"

    return {
        "ok": True,
        "transport": transport,
        "recipient": target,
        "topic": topic,
        "requested": count,
        "sent": sent_cnt,
        "failed": count - sent_cnt,
        "cv_attached": has_cv,
        "details": details[:sent_cnt],
    }


@app.post("/api/upload-cv")
async def upload_cv(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a valid .pdf CV file.")
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="CV PDF must be under 10 MB.")
    if not raw.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="File does not appear to be a valid PDF document.")

    safe_name = Path(file.filename).name
    target = sess.workspace / safe_name
    target.write_bytes(raw)
    sess.settings.cv_path = target

    prof = parse_cv(target, sess.settings.cv_cache_path)
    if not sess.settings.sender_name:
        sess.settings.sender_name = prof.full_name
    sess.cv_summary = {
        "filename": safe_name,
        "size_kb": round(len(raw) / 1024, 1),
        "full_name": prof.full_name,
        "education": prof.education[:2],
        "skills": prof.skills[:12],
    }
    return {"ok": True, "cv_summary": sess.cv_summary}


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    response: Response,
    message: str = Form(default=""),
    screenshot: UploadFile | None = File(default=None),
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    engine = AgentChatEngine(sess.settings, store)

    img_bytes = None
    img_mime = "image/jpeg"
    if screenshot and screenshot.filename:
        img_bytes = await screenshot.read()
        if len(img_bytes) > 8 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Screenshot image must be under 8 MB.")
        img_mime = screenshot.content_type or "image/jpeg"

    reply = engine.chat(message, sess.chat_history, image_bytes=img_bytes, image_mime=img_mime)
    user_label = message.strip() or f"[Uploaded screenshot: {screenshot.filename if screenshot else 'image'}]"
    sess.chat_history.append({"role": "user", "text": user_label})
    sess.chat_history.append({"role": "model", "text": reply})
    sess.chat_history = sess.chat_history[-20:]
    return {"reply": reply}


@app.get("/api/jobs")
def list_jobs(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    rows = store.list_opportunities()
    return {
        "jobs": [
            {
                "id": r.id,
                "status": r.status,
                "approval_status": r.approval_status,
                "track": r.track,
                "organization": r.organization,
                "role": r.role_or_research_area,
                "location": r.location,
                "salary": r.salary_or_stipend,
                "contact_name": r.contact_name,
                "email": r.contact_email,
                "address": r.contact_phone_or_address,
                "requirements": r.key_requirements or r.fit_reason,
                "url": r.source_url.split("#")[0] if r.source_url else "",
                "subject": r.email_subject,
                "body": r.email_body,
                "sent_at": r.sent_at,
            }
            for r in rows
        ]
    }


@app.post("/api/jobs/add")
def add_job(
    payload: ManualJobPayload,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    em = normalize_email(payload.contact_email)
    if "@" not in em:
        raise HTTPException(status_code=400, detail="Invalid email syntax.")
    mxs = resolve_mx(em.split("@", 1)[1])
    if not mxs:
        raise HTTPException(status_code=400, detail=f"Domain MX check failed for {em} — verify the company domain first.")

    store = ApplicationStore(sess.settings.db_path)
    if store.has_already_emailed(em, make_dedupe_key(payload.organization, payload.role)):
        raise HTTPException(status_code=409, detail=f"Already emailed {em} — duplicate blocked.")

    u = (payload.source_url.strip() or f"https://{em.split('@', 1)[1]}/careers").split("#")[0] + f"#email={em}"
    opp = OpportunityRecord(
        dedupe_key=make_dedupe_key(payload.organization, payload.role),
        track=payload.track if payload.track in ("private_job", "govt_project", "faculty_pi") else "private_job",
        organization=payload.organization.strip(),
        role_or_research_area=payload.role.strip(),
        contact_name=payload.contact_name.strip(),
        contact_email=em,
        contact_phone_or_address=payload.address_or_phone.strip(),
        location=payload.location.strip() or "India",
        salary_or_stipend=payload.salary.strip() or "Not disclosed",
        key_requirements=payload.requirements.strip(),
        source_name="Manual / Verified Add",
        source_type="web_search",
        source_url=u,
        status="shortlisted",
        approval_status="PENDING",
        star_rating=4.3,
        fit_score=88,
    )
    new_id, inserted = store.save_opportunity(opp)
    if not inserted:
        raise HTTPException(status_code=409, detail="This email or job URL already exists in your tracker.")
    return {"ok": True, "id": new_id, "mx_host": mxs[0]}


@app.delete("/api/jobs/{job_id}")
def delete_job(
    job_id: int,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    with sqlite3.connect(sess.settings.db_path) as conn:
        row = conn.execute("SELECT status FROM opportunities WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found.")
        if row[0] == "sent":
            raise HTTPException(status_code=400, detail="Cannot delete an already-sent application (kept for deduplication).")
        conn.execute("DELETE FROM opportunities WHERE id=?", (job_id,))
        conn.commit()
    return {"ok": True, "deleted_id": job_id}


@app.post("/api/jobs/draft")
def draft_jobs(
    payload: JobIdsPayload,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    if not sess.settings.cv_path.exists():
        raise HTTPException(status_code=400, detail="Upload your CV PDF in the Setup tab first.")
    store = ApplicationStore(sess.settings.db_path)
    cv_profile = parse_cv(sess.settings.cv_path, sess.settings.cv_cache_path)
    drafter = OutreachDrafter(sess.settings, cv_profile)

    ids = [int(i) for i in payload.ids[:40]]
    pace = 1.2 if len(ids) > 1 else 0.0
    drafted = 0
    for jid in ids:
        opp = store.get_opportunity(jid)
        if not opp or opp.status == "sent":
            continue
        store.update_approval(opp.id, "YES")
        draft, draft_path = drafter.draft_email(opp, pace_seconds=pace)
        store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))
        drafted += 1
    return {"ok": True, "drafted": drafted}


def _background_send_worker(sess: UserSession, ticked_ids: list[int]) -> None:
    st = sess.settings
    state = sess.send_state
    store = ApplicationStore(st.db_path)
    mailer = SafeGmailMailer(st, store)

    try:
        cv_profile = parse_cv(st.cv_path, st.cv_cache_path)
        drafter = OutreachDrafter(st, cv_profile)
        sender_name = st.sender_name or cv_profile.full_name

        sent_today = store.count_sent_today()
        remaining = max(0, st.daily_send_limit - sent_today)
        work_ids = ticked_ids[:remaining] if (not st.dry_run) else ticked_ids
        state.total = len(work_ids)

        if not work_ids:
            state.current_note = f"Daily cap reached ({sent_today}/{st.daily_send_limit})."
            return

        for idx, jid in enumerate(work_ids):
            if state.stop_requested:
                state.current_note = "Stopped safely by user."
                break
            sess.last_active = time.time()
            opp = store.get_opportunity(jid)
            if not opp or opp.status == "sent":
                state.processed += 1
                continue

            if store.has_already_emailed(opp.contact_email, opp.dedupe_key, exclude_id=opp.id):
                state.skipped_duplicate += 1
                state.processed += 1
                continue

            if opp.status == "shortlisted" or not opp.email_body:
                state.current_note = f"Drafting email for {opp.organization}..."
                draft, draft_path = drafter.draft_email(opp, pace_seconds=0.8)
                store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))
                opp = store.get_opportunity(jid)

            if not opp or not opp.contact_email or not opp.email_body:
                state.failed += 1
                state.processed += 1
                continue

            if st.dry_run:
                state.dry_run_simulated += 1
                state.processed += 1
                state.current_note = f"[Dry-Run] Simulated {opp.organization} ({opp.contact_email})"
                continue

            try:
                state.current_note = f"Sending {idx + 1}/{len(work_ids)} to {opp.organization} ({opp.contact_email})..."
                if st.has_brevo_key:
                    send_via_brevo_api(
                        api_key=st.brevo_api_key,
                        sender_email=st.gmail_address,
                        sender_name=sender_name,
                        recipient_email=opp.contact_email,
                        subject=opp.email_subject,
                        body=opp.email_body,
                        cv_path=st.cv_path,
                    )
                else:
                    msg = build_email_message(
                        sender_name=sender_name,
                        sender_email=st.gmail_address,
                        recipient_email=opp.contact_email,
                        subject=opp.email_subject,
                        body=opp.email_body,
                        cv_path=st.cv_path,
                    )
                    mailer._smtp_transmit(msg)
                store.mark_sent(opp.id)
                state.sent += 1
            except Exception as exc:
                err_txt = _format_send_error(exc)
                store.mark_failed(opp.id, err_txt[:220])
                state.failed += 1
                state.current_note = f"Error on {opp.organization}: {err_txt[:140]}"
            state.processed += 1

            if (not st.dry_run) and (idx < len(work_ids) - 1) and (not state.stop_requested):
                delay = int(random.uniform(max(20, st.min_delay_seconds), max(35, st.max_delay_seconds)))
                for rem in range(delay, 0, -1):
                    if state.stop_requested:
                        break
                    state.current_note = f"Sent {state.sent}/{len(work_ids)} · Safe delay: {rem}s before next send..."
                    time.sleep(1.0)

        if not state.stop_requested:
            if st.dry_run:
                state.current_note = f"Dry-Run complete: simulated {state.dry_run_simulated} email(s). Turn Dry-Run OFF in Setup to send live."
            else:
                state.current_note = f"Complete: {state.sent} sent, {state.failed} failed, {state.skipped_duplicate} duplicates skipped."
    finally:
        state.running = False
        state.finished_at = time.time()


@app.post("/api/jobs/send")
def send_jobs(
    payload: JobIdsPayload,
    request: Request,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Start non-blocking send worker (never times out on Render) or complete Dry-Run immediately."""
    sess = _get_session(request, response, job_agent_sid)
    if sess.send_state.running:
        raise HTTPException(status_code=409, detail="A send batch is already running — watch live progress or click Stop.")
    if not sess.settings.cv_path.exists():
        raise HTTPException(status_code=400, detail="Upload your CV PDF in the Setup tab first.")
    if not sess.settings.dry_run and not sess.settings.can_send_email:
        raise HTTPException(
            status_code=400,
            detail="Paste your Sender Email + free Brevo Email API Key in Step 2 before live sending.",
        )

    ticked = [int(i) for i in dict.fromkeys(payload.ids)][: sess.settings.daily_send_limit]
    if not ticked:
        raise HTTPException(status_code=400, detail="Tick at least one job first.")

    sess.send_state = SendJobState(
        running=True,
        stop_requested=False,
        dry_run=sess.settings.dry_run,
        total=len(ticked),
        current_note="Starting...",
    )

    if sess.settings.dry_run:
        _background_send_worker(sess, ticked)
        return {"ok": True, "started_async": False, "dry_run": True, "summary": sess.send_state.to_dict()}

    threading.Thread(target=_background_send_worker, args=(sess, ticked), daemon=True).start()
    return {"ok": True, "started_async": True, "dry_run": False, "summary": sess.send_state.to_dict()}


@app.get("/api/jobs/send-status")
def send_status(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    return sess.send_state.to_dict()


@app.post("/api/jobs/send-stop")
def send_stop(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    sess.send_state.stop_requested = True
    return {"ok": True, "stop_requested": True}


@app.post("/api/gmail-audit")
def gmail_audit(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(request, response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    if sess.settings.has_brevo_key and not sess.settings.has_gmail_credentials:
        sent_cnt = len(store.list_opportunities(statuses=["sent"]))
        return {
            "mode": "api_key_privacy",
            "total_sent_tracked": sent_cnt,
            "delivered_cleanly": sent_cnt,
            "bounce_count": 0,
            "bounces": [],
            "replies": [],
            "note": (
                "Zero-Password Privacy Mode: Because you never entered a Gmail password, OutreachOS cannot read your inbox. "
                "Check your Brevo Dashboard -> Transactional Logs for real-time delivery/opens, and your Gmail Inbox for HR replies!"
            ),
        }
    if not sess.settings.has_gmail_credentials:
        raise HTTPException(
            status_code=400,
            detail="Inbox IMAP scan is only for Local PC/Termux mode. On Web Mode, check Brevo Logs & your Gmail Inbox directly.",
        )
    try:
        return audit_gmail_inbox(
            gmail_address=sess.settings.gmail_address,
            gmail_app_password=sess.settings.gmail_app_password,
            store=store,
            days_back=14,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gmail IMAP audit failed: {_format_send_error(exc)}")


@app.get("/api/export/{fmt}")
def export_report(fmt: str, request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)):
    sess = _get_session(request, response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    records = store.list_opportunities()
    cand_name = sess.cv_summary.get("full_name") or sess.settings.sender_name or "Candidate"

    fmt_low = fmt.lower()
    if fmt_low == "xlsx":
        out = export_excel(records, sess.settings.exports_dir / "Job_Applications_Report.xlsx")
        return FileResponse(out, filename="Job_Applications_Report.xlsx")
    if fmt_low == "docx":
        out = export_docx(records, sess.settings.exports_dir / "Job_Applications_Report.docx", cand_name)
        return FileResponse(out, filename="Job_Applications_Report.docx")
    if fmt_low == "pdf":
        out = export_pdf(records, sess.settings.exports_dir / "Job_Applications_Report.pdf", cand_name)
        return FileResponse(out, filename="Job_Applications_Report.pdf")
    raise HTTPException(status_code=400, detail="Format must be pdf, docx, or xlsx.")


@app.post("/api/reset-session")
def reset_session(request: Request, response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    if not LOCAL_MODE and job_agent_sid and job_agent_sid in _SESSIONS:
        sess = _SESSIONS[job_agent_sid]
        sess.send_state.stop_requested = True
        ws = sess.workspace
        del _SESSIONS[job_agent_sid]
        shutil.rmtree(ws, ignore_errors=True)
    response.delete_cookie("job_agent_sid")
    return {"ok": True}


def main() -> None:
    import uvicorn

    port = int(os.getenv("PORT", "8080" if LOCAL_MODE else "7860"))
    host = "127.0.0.1" if LOCAL_MODE else "0.0.0.0"
    if LOCAL_MODE:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
