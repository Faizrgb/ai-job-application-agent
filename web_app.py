"""Web-based AI Job Application Agent (Chrome UI for Laptop, Samsung Termux & Render Free Hosting).

Features:
- Per-browser HttpOnly session isolation (RAM-only credentials, isolated temp workspace & SQLite).
- Curated + live-refreshable Gemini model dropdown (no arbitrary manual typos).
- Dedicated /guide instructions page for 16-char Gmail App Password & Free Gemini API Key setup.
- Safe daily send cap (default 20, max 40/day) + Sample Test Email sender (1-10 distinct test emails).
"""

from __future__ import annotations

import os
import secrets
import shutil
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from chat_engine import AgentChatEngine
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

DEFAULT_GEMINI_MODELS = [
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Fastest / High Free Quota — Recommended)"},
    {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash (Latest Balanced)"},
    {"id": "gemini-3.5-pro", "label": "Gemini 3.5 Pro (Deep Reasoning)"},
    {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (Stable Fallback)"},
    {"id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash-Lite (Lightweight Fallback)"},
]


@dataclass
class UserSession:
    session_id: str
    workspace: Path
    settings: Settings
    chat_history: list[dict[str, str]] = field(default_factory=list)
    cv_summary: dict[str, Any] = field(default_factory=dict)


_SESSIONS: dict[str, UserSession] = {}
_LOCK = threading.Lock()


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


def _get_session(response: Response, session_id: str | None) -> UserSession:
    with _LOCK:
        if LOCAL_MODE:
            sid = "local"
            if sid not in _SESSIONS:
                _SESSIONS[sid] = _create_session(sid)
            return _SESSIONS[sid]

        sid = session_id if (session_id and session_id in _SESSIONS) else secrets.token_urlsafe(20)
        if sid not in _SESSIONS:
            _SESSIONS[sid] = _create_session(sid)
        response.set_cookie(
            key="job_agent_sid",
            value=sid,
            httponly=True,
            samesite="lax",
            max_age=60 * 60 * 12,
        )
        return _SESSIONS[sid]


app = FastAPI(title="AI Job Application Agent", version="1.1.0")


class SetupPayload(BaseModel):
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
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
    count: int = 5


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


@app.get("/", response_class=HTMLResponse)
def index(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> str:
    _get_session(response, job_agent_sid)
    return (TEMPLATES_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/guide", response_class=HTMLResponse)
def guide_page() -> str:
    return (TEMPLATES_DIR / "guide.html").read_text(encoding="utf-8")


@app.get("/api/models")
def list_available_models(
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Return available Gemini models — dynamically queries Google AI Studio if user saved an API key."""
    sess = _get_session(response, job_agent_sid)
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
                if any(bad in name for bad in ("embedding", "imagen", "veo", "tts", "audio", "live", "aqa")):
                    continue
                if actions and "generateContent" not in actions:
                    continue
                if name not in seen:
                    seen.add(name)
                    disp = getattr(m, "display_name", "") or name
                    fetched.append({"id": name, "label": f"{disp} ({name})"})
            if fetched:
                # Sort newest versions first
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
def get_state(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    rows = store.list_opportunities()
    return {
        "local_mode": LOCAL_MODE,
        "has_gemini_key": sess.settings.has_gemini_key,
        "gemini_model": sess.settings.gemini_drafting_model,
        "has_gmail": sess.settings.has_gmail_credentials,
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
    }


@app.post("/api/setup")
def save_setup(
    payload: SetupPayload,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    st = sess.settings
    if payload.gemini_api_key.strip():
        st.gemini_api_key = payload.gemini_api_key.strip()
    if payload.gemini_model.strip():
        st.gemini_drafting_model = payload.gemini_model.strip()
        st.gemini_extraction_model = payload.gemini_model.strip()
    if payload.gmail_address.strip():
        st.gmail_address = payload.gmail_address.strip()
    if payload.gmail_app_password.strip():
        st.gmail_app_password = payload.gmail_app_password.replace(" ", "").strip()
    if payload.sender_name.strip():
        st.sender_name = payload.sender_name.strip()
    # Default 20, safe max 40/day
    st.daily_send_limit = max(1, min(int(payload.daily_send_limit or 20), 40))
    st.dry_run = bool(payload.dry_run)
    return {"ok": True, "dry_run": st.dry_run, "daily_send_limit": st.daily_send_limit, "gemini_model": st.gemini_drafting_model}


@app.post("/api/test-send")
def send_sample_test_emails(
    payload: SampleTestPayload,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Send 1-10 distinct sample test emails to a user-provided test address to verify Gmail SMTP & CV attachment."""
    sess = _get_session(response, job_agent_sid)
    st = sess.settings
    if not st.has_gmail_credentials:
        raise HTTPException(status_code=400, detail="Enter and save your Gmail address & 16-char Gmail App Password first.")

    target = normalize_email(payload.test_email)
    if "@" not in target or "." not in target.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Enter a valid test recipient email address.")

    count = max(1, min(int(payload.count or 5), 10))
    sender_name = st.sender_name or sess.cv_summary.get("full_name") or "Candidate"
    has_cv = st.cv_path.exists()

    sample_roles = [
        ("Junior Bioinformatics Analyst", "Sample Biotech Lab #1"),
        ("Clinical Genomics Associate", "Sample Genomics Centre #2"),
        ("Research Associate - Computational Biology", "Sample Research Institute #3"),
        ("NGS Pipeline Engineer", "Sample Diagnostics Pvt. Ltd. #4"),
        ("Life Sciences Data Analyst", "Sample Pharma R&D #5"),
        ("Project Associate - Genomics", "Sample University Lab #6"),
        ("Bioinformatics Application Specialist", "Sample Life Sciences #7"),
        ("Molecular Data Curator", "Sample Precision Oncology #8"),
        ("Junior Biostatistician", "Sample Clinical CRO #9"),
        ("Discovery Informatics Trainee", "Sample Biopharma #10"),
    ]

    store = ApplicationStore(st.db_path)
    mailer = SafeGmailMailer(st, store)

    sent_items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []

    for i in range(count):
        role, org = sample_roles[i % len(sample_roles)]
        subject = f"[Sample Test {i + 1}/{count}] Application for {role} - {sender_name}"
        body = (
            f"Dear Hiring Team,\n\n"
            f"This is automated sample test email #{i + 1} of {count} verifying outreach for the "
            f"{role} position at {org}.\n\n"
            f"{'Your unaltered CV PDF (' + st.cv_path.name + ') is attached to confirm attachment integrity.' if has_cv else 'Tip: Upload your CV PDF in Step A to also verify PDF attachment delivery.'}\n\n"
            f"Best regards,\n{sender_name}"
        )
        try:
            if has_cv:
                msg = build_email_message(
                    sender_name=sender_name,
                    sender_email=st.gmail_address,
                    recipient_email=target,
                    subject=subject,
                    body=body,
                    cv_path=st.cv_path,
                )
            else:
                msg = EmailMessage()
                msg["From"] = f"{sender_name} <{st.gmail_address}>"
                msg["To"] = target
                msg["Subject"] = subject
                msg.set_content(body, subtype="plain", charset="utf-8")

            mailer._smtp_transmit(msg)
            sent_items.append({"index": i + 1, "subject": subject, "cv_attached": has_cv})
            if i < count - 1:
                time.sleep(2.0)
        except Exception as exc:
            failed_items.append({"index": i + 1, "error": str(exc)[:180]})
            break  # Stop immediately if Gmail auth/SMTP fails

    if not sent_items and failed_items:
        raise HTTPException(status_code=500, detail=f"Test send failed: {failed_items[0]['error']}")

    return {
        "ok": True,
        "recipient": target,
        "requested": count,
        "sent": len(sent_items),
        "failed": len(failed_items),
        "cv_attached": has_cv,
        "details": sent_items,
        "errors": failed_items,
    }


@app.post("/api/upload-cv")
async def upload_cv(
    response: Response,
    file: UploadFile = File(...),
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a valid .pdf CV file.")
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="CV PDF must be under 10 MB.")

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
    response: Response,
    message: str = Form(default=""),
    screenshot: UploadFile | None = File(default=None),
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    store = ApplicationStore(sess.settings.db_path)
    engine = AgentChatEngine(sess.settings, store)

    img_bytes = None
    img_mime = "image/jpeg"
    if screenshot and screenshot.filename:
        img_bytes = await screenshot.read()
        img_mime = screenshot.content_type or "image/jpeg"

    reply = engine.chat(message, sess.chat_history, image_bytes=img_bytes, image_mime=img_mime)
    user_label = message.strip() or f"[Uploaded screenshot: {screenshot.filename if screenshot else 'image'}]"
    sess.chat_history.append({"role": "user", "text": user_label})
    sess.chat_history.append({"role": "model", "text": reply})
    sess.chat_history = sess.chat_history[-20:]
    return {"reply": reply}


@app.get("/api/jobs")
def list_jobs(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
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
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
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


@app.post("/api/jobs/draft")
def draft_jobs(
    payload: JobIdsPayload,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    if not sess.settings.cv_path.exists():
        raise HTTPException(status_code=400, detail="Upload your CV PDF in the Setup tab first.")
    store = ApplicationStore(sess.settings.db_path)
    cv_profile = parse_cv(sess.settings.cv_path, sess.settings.cv_cache_path)
    drafter = OutreachDrafter(sess.settings, cv_profile)

    drafted = 0
    for jid in payload.ids[:40]:
        opp = store.get_opportunity(int(jid))
        if not opp or opp.status == "sent":
            continue
        store.update_approval(opp.id, "YES")
        draft, draft_path = drafter.draft_email(opp)
        store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))
        drafted += 1
    return {"ok": True, "drafted": drafted}


@app.post("/api/jobs/send")
def send_jobs(
    payload: JobIdsPayload,
    response: Response,
    job_agent_sid: str | None = Cookie(default=None),
) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    if not sess.settings.cv_path.exists():
        raise HTTPException(status_code=400, detail="Upload your CV PDF in the Setup tab first.")
    if not sess.settings.dry_run and not sess.settings.has_gmail_credentials:
        raise HTTPException(status_code=400, detail="Enter Gmail address & App Password in Setup before live sending.")

    store = ApplicationStore(sess.settings.db_path)
    all_rows = store.list_opportunities(statuses=["shortlisted", "drafted"])
    ticked = set(int(i) for i in payload.ids)
    for r in all_rows:
        if r.id is not None:
            store.update_approval(r.id, "YES" if r.id in ticked else "PENDING")

    cv_profile = parse_cv(sess.settings.cv_path, sess.settings.cv_cache_path)
    drafter = OutreachDrafter(sess.settings, cv_profile)
    for jid in ticked:
        opp = store.get_opportunity(jid)
        if opp and opp.status == "shortlisted":
            draft, draft_path = drafter.draft_email(opp)
            store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))

    mailer = SafeGmailMailer(sess.settings, store)
    summary = mailer.send_approved_drafts(
        live=(not sess.settings.dry_run),
        limit=min(len(ticked), sess.settings.daily_send_limit),
    )
    return {"ok": True, "dry_run": sess.settings.dry_run, "summary": summary}


@app.post("/api/gmail-audit")
def gmail_audit(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    sess = _get_session(response, job_agent_sid)
    if not sess.settings.has_gmail_credentials:
        raise HTTPException(status_code=400, detail="Enter your Gmail address & App Password in the Setup tab first.")
    store = ApplicationStore(sess.settings.db_path)
    try:
        return audit_gmail_inbox(
            gmail_address=sess.settings.gmail_address,
            gmail_app_password=sess.settings.gmail_app_password,
            store=store,
            days_back=14,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gmail IMAP audit failed: {exc}")


@app.get("/api/export/{fmt}")
def export_report(fmt: str, response: Response, job_agent_sid: str | None = Cookie(default=None)):
    sess = _get_session(response, job_agent_sid)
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
def reset_session(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> dict[str, Any]:
    if not LOCAL_MODE and job_agent_sid and job_agent_sid in _SESSIONS:
        ws = _SESSIONS[job_agent_sid].workspace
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
