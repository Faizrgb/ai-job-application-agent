"""Web-based AI Job Application Agent (Chrome UI for Laptop, Samsung Termux & Hugging Face Spaces).

Architecture:
- Pure Python FastAPI server with embedded responsive 4-Tab Dark-Mode SPA (zero Node/npm build needed).
- Multi-user session isolation via HttpOnly session cookie: each browser gets its own isolated
  SQLite DB, unaltered CV PDF, and RAM-only credentials (never written to disk in hosted mode).
- Local mode (LOCAL_MODE=true): loads defaults from .env and persists to ./data/.
- Hosted mode (Hugging Face Spaces / Docker): listens on $PORT (default 7860) with isolated sessions.
"""

from __future__ import annotations

import os
import secrets
import shutil
import threading
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from chat_engine import AgentChatEngine
from src.config import PROJECT_ROOT, Settings, load_settings
from src.cv_parser import parse_cv
from src.drafter import OutreachDrafter
from src.email_verifier import normalize_email, resolve_mx
from src.exporter import export_docx, export_excel, export_pdf
from src.gmail_audit import audit_gmail_inbox
from src.mailer import SafeGmailMailer
from src.models import OpportunityRecord
from src.storage import ApplicationStore, make_dedupe_key

LOCAL_MODE = os.getenv("LOCAL_MODE", "false").strip().lower() in ("1", "true", "yes")
SESSIONS_ROOT = PROJECT_ROOT / "sessions"
SESSIONS_ROOT.mkdir(parents=True, exist_ok=True)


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
        gemini_extraction_model="gemini-2.5-flash",
        gemini_drafting_model="gemini-2.5-flash",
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


app = FastAPI(title="AI Job Application Agent", version="1.0.0")


class SetupPayload(BaseModel):
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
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


@app.get("/", response_class=HTMLResponse)
def index(response: Response, job_agent_sid: str | None = Cookie(default=None)) -> str:
    _get_session(response, job_agent_sid)
    return WEB_UI_HTML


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
    st.daily_send_limit = max(1, min(int(payload.daily_send_limit or 20), 25))
    st.dry_run = bool(payload.dry_run)
    return {"ok": True, "dry_run": st.dry_run, "daily_send_limit": st.daily_send_limit}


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
    for jid in payload.ids[:20]:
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
    # Mark ONLY the explicitly ticked IDs as YES so unticked rows are never sent
    all_rows = store.list_opportunities(statuses=["shortlisted", "drafted"])
    ticked = set(int(i) for i in payload.ids)
    for r in all_rows:
        if r.id is not None:
            store.update_approval(r.id, "YES" if r.id in ticked else "PENDING")

    # Auto-draft any ticked shortlisted item that has no draft yet
    cv_profile = parse_cv(sess.settings.cv_path, sess.settings.cv_cache_path)
    drafter = OutreachDrafter(sess.settings, cv_profile)
    for jid in ticked:
        opp = store.get_opportunity(jid)
        if opp and opp.status == "shortlisted":
            draft, draft_path = drafter.draft_email(opp)
            store.save_draft(opp.id, draft.subject, draft.body, str(draft_path))

    mailer = SafeGmailMailer(sess.settings, store)
    summary = mailer.send_approved_drafts(live=(not sess.settings.dry_run), limit=min(len(ticked), sess.settings.daily_send_limit))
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


WEB_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>AI Job Application Agent — Web Workspace</title>
<style>
  :root {
    --bg: #0a101d; --panel: #111a2c; --border: #22324f; --text: #e6eef8; --muted: #8fa5c4;
    --blue: #38bdf8; --green: #22c55e; --amber: #f59e0b; --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--text); }
  .app { max-width: 1120px; margin: 0 auto; padding: 14px 14px 80px; }
  header {
    background: linear-gradient(135deg, #0f2440, #142138); border: 1px solid #284166;
    border-radius: 14px; padding: 14px 18px; margin-bottom: 12px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
  }
  h1 { margin: 0; font-size: 18px; color: #fff; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .pills { display: flex; flex-wrap: wrap; gap: 6px; }
  .pill { font-size: 11px; padding: 3px 9px; border-radius: 999px; background: #192944; border: 1px solid #2e4872; color: #cbd5e1; font-weight: 600; }
  .pill.ok { background: #14532d; border-color: #22c55e; color: #86efac; }
  .pill.warn { background: #78350f; border-color: #f59e0b; color: #fde68a; }
  .tabs { display: flex; gap: 6px; overflow-x: auto; margin-bottom: 12px; padding-bottom: 2px; }
  .tab {
    flex: 1; min-width: 115px; text-align: center; padding: 10px 12px; border-radius: 10px;
    background: var(--panel); border: 1px solid var(--border); color: var(--muted);
    font-weight: 600; font-size: 13px; cursor: pointer;
  }
  .tab.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
  .pane { display: none; }
  .pane.active { display: block; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 15px; margin-bottom: 12px; }
  .card h2 { margin: 0 0 10px; font-size: 15px; color: #fff; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; font-weight: 600; }
  input, select, textarea {
    width: 100%; background: #0b1322; color: var(--text); border: 1px solid #2b3f63;
    border-radius: 8px; padding: 9px 11px; font-size: 13.5px;
  }
  .grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; }
  button {
    background: #1d3557; color: #fff; border: 1px solid #355888; border-radius: 8px;
    padding: 9px 14px; font-size: 13px; font-weight: 600; cursor: pointer;
  }
  button.primary { background: #0284c7; border-color: #38bdf8; }
  button.green { background: #15803d; border-color: #22c55e; }
  button.red { background: #991b1b; border-color: #ef4444; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .chat-box {
    height: 390px; overflow-y: auto; background: #09101d; border: 1px solid var(--border);
    border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 10px;
  }
  .msg { max-width: 88%; padding: 10px 12px; border-radius: 10px; font-size: 13.5px; white-space: pre-wrap; line-height: 1.45; }
  .msg.user { align-self: flex-end; background: #0369a1; color: #fff; }
  .msg.bot { align-self: flex-start; background: #162238; border: 1px solid #263a5c; color: var(--text); }
  .chat-input { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; align-items: center; }
  .chat-input input[type="text"] { flex: 1; min-width: 200px; }
  .job-card {
    background: #0d1626; border: 1px solid #22324f; border-radius: 10px; padding: 12px; margin-bottom: 10px;
  }
  .job-card.sent { border-color: #166534; background: #0e1e17; }
  .job-head { display: flex; gap: 10px; align-items: flex-start; }
  .job-head input[type="checkbox"] { width: 18px; height: 18px; margin-top: 3px; accent-color: var(--green); }
  .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--blue); }
  .draft-pre { background: #070d18; border: 1px solid #1d2d4a; border-radius: 8px; padding: 8px 10px; font-size: 12px; white-space: pre-wrap; margin-top: 8px; color: #cbd5e1; }
  .toast { position: fixed; bottom: 16px; right: 16px; background: #0284c7; color: #fff; padding: 10px 14px; border-radius: 10px; font-size: 13px; font-weight: 600; display: none; z-index: 99; }
</style>
</head>
<body>
<div class="app">
  <header>
    <div>
      <h1>AI Job Application Agent</h1>
      <div class="sub">Bring your own free Gemini key + Gmail App Password + CV PDF &mdash; 100% session-isolated &amp; $0 cost</div>
    </div>
    <div class="pills" id="statusPills"></div>
  </header>

  <div class="tabs">
    <div class="tab active" onclick="openTab('setup', this)">1. Setup</div>
    <div class="tab" onclick="openTab('chat', this)">2. AI Chat &amp; Screenshot</div>
    <div class="tab" onclick="openTab('jobs', this)">3. Jobs &amp; Send</div>
    <div class="tab" onclick="openTab('audit', this)">4. Gmail Audit &amp; Exports</div>
  </div>

  <!-- TAB 1: SETUP -->
  <div id="tab-setup" class="pane active">
    <div class="card">
      <h2>Step A: Upload Your Unaltered CV (PDF)</h2>
      <input type="file" id="cvFile" accept=".pdf" />
      <div class="btn-row"><button class="primary" onclick="uploadCV()">Upload &amp; Parse CV</button></div>
      <div id="cvInfo" style="margin-top:10px;font-size:12.5px;color:#86efac;"></div>
    </div>

    <div class="card">
      <h2>Step B: Your Own Credentials (Session-Only, Never Shared)</h2>
      <div class="grid2">
        <div>
          <label>Your Free Gemini API Key (Optional — from aistudio.google.com)</label>
          <input type="password" id="geminiKey" placeholder="Paste your own AI Studio key (leave blank for Zero-Key mode)" />
        </div>
        <div>
          <label>Gemini Model</label>
          <input type="text" id="geminiModel" value="gemini-2.5-flash" />
        </div>
        <div>
          <label>Your Gmail Address</label>
          <input type="email" id="gmailAddr" placeholder="you@gmail.com" />
        </div>
        <div>
          <label>Your 16-Char Gmail App Password (NOT login password)</label>
          <input type="password" id="gmailPass" placeholder="xxxx xxxx xxxx xxxx" />
        </div>
        <div>
          <label>Your Full Name (for Email From &amp; Signature)</label>
          <input type="text" id="senderName" placeholder="Auto-filled from CV" />
        </div>
        <div>
          <label>Daily Send Cap (Safe Max: 20/day)</label>
          <input type="number" id="dailyCap" value="20" min="1" max="25" />
        </div>
      </div>
      <label style="display:flex;align-items:center;gap:8px;margin-top:12px;cursor:pointer;">
        <input type="checkbox" id="dryRun" checked style="width:18px;height:18px;" />
        <span><strong>DRY-RUN SAFETY LOCK ON</strong> (Draft &amp; simulate only — uncheck ONLY when ready to send real emails)</span>
      </label>
      <div class="btn-row">
        <button class="green" onclick="saveSetup()">Save Session Settings</button>
        <button class="red" onclick="resetSession()">Clear Session &amp; Keys</button>
      </div>
    </div>
  </div>

  <!-- TAB 2: CHAT + SCREENSHOT -->
  <div id="tab-chat" class="pane">
    <div class="card">
      <h2>Plain-English AI Assistant + LinkedIn Screenshot Reader</h2>
      <div class="chat-box" id="chatBox">
        <div class="msg bot">Hello! Upload your CV &amp; free Gemini API key in the Setup tab, then ask me in plain English:
- "Search bioinformatics jobs in Delhi NCR"
- "Verify hr@company.com"
- Upload a LinkedIn job screenshot below and I'll extract the role, verify the email via DNS MX, and add it to your Jobs tab!</div>
      </div>
      <div class="chat-input">
        <input type="file" id="shotFile" accept="image/*" style="max-width:210px;" title="Optional LinkedIn job screenshot" />
        <input type="text" id="chatMsg" placeholder="Ask anything in English (e.g. 'Find biotech roles in Noida' or upload a screenshot)..." onkeydown="if(event.key==='Enter')sendChat()" />
        <button class="primary" onclick="sendChat()">Send</button>
      </div>
    </div>
  </div>

  <!-- TAB 3: JOBS & SEND -->
  <div id="tab-jobs" class="pane">
    <div class="card">
      <h2>Add a Verified Opportunity Manually (Auto DNS-MX Checked)</h2>
      <div class="grid2">
        <input id="mOrg" placeholder="Company / Institute Name *" />
        <input id="mRole" placeholder="Job Title / Position *" />
        <input id="mEmail" placeholder="Verified HR / PI Email *" />
        <input id="mLoc" placeholder="City / Location (e.g. Noida)" />
        <input id="mSalary" placeholder="Salary / Stipend (e.g. Rs. 40,000/mo)" />
        <input id="mAddr" placeholder="Office Address &amp; Phone" />
      </div>
      <div class="btn-row"><button class="primary" onclick="addManualJob()">MX-Verify &amp; Add to Shortlist</button></div>
    </div>

    <div class="card">
      <h2>Tracked Jobs — Tick Exact Rows to Draft or Send</h2>
      <div class="btn-row" style="margin-top:0;margin-bottom:12px;">
        <button onclick="loadJobs()">Refresh List</button>
        <button class="primary" onclick="draftSelected()">Draft Personalized Emails for Ticked</button>
        <button class="green" onclick="sendSelected()">Send Ticked Drafts (Respects Dry-Run &amp; Cap)</button>
      </div>
      <div id="jobsList"></div>
    </div>
  </div>

  <!-- TAB 4: GMAIL AUDIT & EXPORTS -->
  <div id="tab-audit" class="pane">
    <div class="card">
      <h2>Live Read-Only Gmail Bounce &amp; HR Reply Scanner</h2>
      <p style="font-size:12.5px;color:#8fa5c4;margin:0 0 10px;">Scans All Mail, Spam &amp; Trash (read-only) to verify which applications landed cleanly vs. bounced and surfaces HR replies.</p>
      <button class="primary" onclick="runAudit()">Scan My Gmail Inbox Now</button>
      <div id="auditOut" style="margin-top:12px;font-size:13px;"></div>
    </div>

    <div class="card">
      <h2>Download Full Tracked Applications Report</h2>
      <div class="btn-row">
        <a href="/api/export/pdf" target="_blank"><button class="primary">Download PDF (.pdf)</button></a>
        <a href="/api/export/docx" target="_blank"><button class="primary">Download Word (.docx)</button></a>
        <a href="/api/export/xlsx" target="_blank"><button class="green">Download Excel (.xlsx)</button></a>
      </div>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
const selectedIds = new Set();

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.style.display = 'block';
  setTimeout(() => t.style.display = 'none', 3200);
}

function openTab(name, el) {
  document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  el.classList.add('active');
  if (name === 'jobs') loadJobs();
}

async function refreshState() {
  const r = await fetch('/api/state'); const s = await r.json();
  document.getElementById('statusPills').innerHTML = `
    <span class="pill ${s.cv_uploaded?'ok':'warn'}">CV: ${s.cv_uploaded?'Ready':'Upload CV'}</span>
    <span class="pill ${s.has_gemini_key?'ok':''}">Gemini: ${s.has_gemini_key?'Connected':'Zero-Key Mode'}</span>
    <span class="pill ${s.has_gmail?'ok':''}">Gmail: ${s.has_gmail?'Ready':'Not Set'}</span>
    <span class="pill ${s.dry_run?'warn':'ok'}">${s.dry_run?'DRY-RUN LOCK':'LIVE SEND ON'}</span>
    <span class="pill">Sent Today: ${s.sent_today}/${s.daily_send_limit}</span>
  `;
  document.getElementById('dryRun').checked = s.dry_run;
  document.getElementById('dailyCap').value = s.daily_send_limit;
  if (s.gmail_address) document.getElementById('gmailAddr').value = s.gmail_address;
  if (s.sender_name) document.getElementById('senderName').value = s.sender_name;
  if (s.cv_summary && s.cv_summary.full_name) {
    document.getElementById('cvInfo').textContent = `Loaded: ${s.cv_summary.filename} | Name: ${s.cv_summary.full_name} | Top Skills: ${(s.cv_summary.skills||[]).slice(0,6).join(', ')}`;
  }
}

async function uploadCV() {
  const f = document.getElementById('cvFile').files[0];
  if (!f) return toast('Choose a PDF CV file first.');
  const fd = new FormData(); fd.append('file', f);
  const r = await fetch('/api/upload-cv', {method:'POST', body:fd});
  const d = await r.json();
  if (!r.ok) return toast(d.detail || 'Upload failed');
  toast('CV parsed cleanly!'); refreshState();
}

async function saveSetup() {
  const body = {
    gemini_api_key: document.getElementById('geminiKey').value,
    gemini_model: document.getElementById('geminiModel').value,
    gmail_address: document.getElementById('gmailAddr').value,
    gmail_app_password: document.getElementById('gmailPass').value,
    sender_name: document.getElementById('senderName').value,
    daily_send_limit: parseInt(document.getElementById('dailyCap').value, 10) || 20,
    dry_run: document.getElementById('dryRun').checked,
  };
  const r = await fetch('/api/setup', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const d = await r.json();
  if (!r.ok) return toast(d.detail || 'Save failed');
  document.getElementById('geminiKey').value = '';
  document.getElementById('gmailPass').value = '';
  toast('Session settings saved in memory!'); refreshState();
}

async function resetSession() {
  await fetch('/api/reset-session', {method:'POST'});
  toast('Session & keys cleared.'); location.reload();
}

function addMsg(cls, text) {
  const b = document.getElementById('chatBox');
  const div = document.createElement('div');
  div.className = 'msg ' + cls; div.textContent = text;
  b.appendChild(div); b.scrollTop = b.scrollHeight;
}

async function sendChat() {
  const inp = document.getElementById('chatMsg');
  const shot = document.getElementById('shotFile').files[0];
  const txt = inp.value.trim();
  if (!txt && !shot) return;
  addMsg('user', txt || `[Uploaded screenshot: ${shot.name}]`);
  inp.value = '';
  const fd = new FormData(); fd.append('message', txt);
  if (shot) fd.append('screenshot', shot);
  document.getElementById('shotFile').value = '';
  addMsg('bot', 'Working...');
  const b = document.getElementById('chatBox');
  const pending = b.lastChild;
  const r = await fetch('/api/chat', {method:'POST', body:fd});
  const d = await r.json();
  pending.textContent = d.reply || d.detail || 'Error';
  refreshState();
}

function esc(s) { return String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

async function loadJobs() {
  const r = await fetch('/api/jobs'); const d = await r.json();
  const el = document.getElementById('jobsList');
  if (!d.jobs.length) { el.innerHTML = '<div style="color:#8fa5c4;font-size:13px;">No jobs tracked yet. Add one above or ask the AI Chat tab to find / extract from a screenshot!</div>'; return; }
  el.innerHTML = d.jobs.map(j => `
    <div class="job-card ${j.status==='sent'?'sent':''}">
      <div class="job-head">
        ${j.status==='sent' ? '<span>&#9989;</span>' : `<input type="checkbox" ${selectedIds.has(j.id)?'checked':''} onchange="if(this.checked)selectedIds.add(${j.id});else selectedIds.delete(${j.id});" />`}
        <div style="flex:1;">
          <strong>#${j.id} &middot; ${esc(j.organization)}</strong> &mdash; ${esc(j.role)}
          <div style="font-size:12px;color:#8fa5c4;margin-top:3px;">
            Status: <b>${esc(j.status.toUpperCase())}</b> &bull; ${esc(j.location)} &bull; ${esc(j.salary)} &bull; <span class="mono">${esc(j.email)}</span>
          </div>
          ${j.body ? `<div class="draft-pre"><b>Subject:</b> ${esc(j.subject)}\n\n${esc(j.body)}</div>` : ''}
        </div>
      </div>
    </div>
  `).join('');
}

async function addManualJob() {
  const payload = {
    organization: document.getElementById('mOrg').value,
    role: document.getElementById('mRole').value,
    contact_email: document.getElementById('mEmail').value,
    location: document.getElementById('mLoc').value,
    salary: document.getElementById('mSalary').value,
    address_or_phone: document.getElementById('mAddr').value,
  };
  const r = await fetch('/api/jobs/add', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  const d = await r.json();
  if (!r.ok) return toast(d.detail || 'Add failed');
  toast(`Verified MX (${d.mx_host}) & added #${d.id}!`);
  ['mOrg','mRole','mEmail','mLoc','mSalary','mAddr'].forEach(i => document.getElementById(i).value = '');
  loadJobs(); refreshState();
}

async function draftSelected() {
  const ids = Array.from(selectedIds);
  if (!ids.length) return toast('Tick at least one job first.');
  toast('Drafting personalized emails...');
  const r = await fetch('/api/jobs/draft', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ids})});
  const d = await r.json();
  if (!r.ok) return toast(d.detail || 'Draft failed');
  toast(`Drafted ${d.drafted} email(s) — review previews below!`);
  loadJobs(); refreshState();
}

async function sendSelected() {
  const ids = Array.from(selectedIds);
  if (!ids.length) return toast('Tick at least one job first.');
  if (!confirm(`Proceed to send/simulate ${ids.length} ticked email(s)? (Respects your DRY-RUN toggle & daily cap.)`)) return;
  toast('Processing sends safely...');
  const r = await fetch('/api/jobs/send', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ids})});
  const d = await r.json();
  if (!r.ok) return toast(d.detail || 'Send failed');
  toast(`Done! Sent=${d.summary.sent}, Simulated=${d.summary.dry_run_simulated}, Failed=${d.summary.failed}`);
  selectedIds.clear(); loadJobs(); refreshState();
}

async function runAudit() {
  const out = document.getElementById('auditOut');
  out.textContent = 'Scanning Gmail All Mail, Spam & Trash (read-only)...';
  const r = await fetch('/api/gmail-audit', {method:'POST'});
  const d = await r.json();
  if (!r.ok) { out.textContent = d.detail || 'Audit failed'; return; }
  out.innerHTML = `
    <div><b>Tracked Sent:</b> ${d.total_sent_tracked} &bull; <b style="color:#22c55e;">Cleanly Delivered:</b> ${d.delivered_cleanly} &bull; <b style="color:#ef4444;">Bounces:</b> ${d.bounce_count}</div>
    ${d.bounces.length ? '<h4 style="color:#fca5a5;">Bounces Detected:</h4>' + d.bounces.map(b => `<div class="draft-pre">${esc(b.email)} (${esc(b.organization)}) — ${esc(b.reason)}</div>`).join('') : '<div style="color:#86efac;margin-top:8px;">Zero bounces detected!</div>'}
    ${d.replies.length ? '<h4 style="color:#7dd3fc;">Recent HR Replies / Auto-Acks:</h4>' + d.replies.map(x => `<div class="draft-pre"><b>${esc(x.from)}</b> | ${esc(x.subject)}\n${esc(x.snippet)}</div>`).join('') : ''}
  `;
}

refreshState();
</script>
</body>
</html>
"""


def main() -> None:
    import uvicorn

    port = int(os.getenv("PORT", "8080" if LOCAL_MODE else "7860"))
    host = "127.0.0.1" if LOCAL_MODE else "0.0.0.0"
    if LOCAL_MODE:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
