"""Self-contained unit & web-app tests (zero dependency on any personal CV or live credentials)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

from src.config import Settings
from src.cv_parser import compute_file_sha256, parse_cv
from src.drafter import OutreachDrafter
from src.email_verifier import extract_emails_from_text, verify_extracted_email
from src.exporter import export_docx, export_excel, export_pdf
from src.mailer import SafeGmailMailer, build_email_message
from src.models import OpportunityRecord
from src.storage import ApplicationStore, make_dedupe_key
from web_app import app


def _make_sample_cv(path: Path) -> Path:
    c = canvas.Canvas(str(path))
    c.drawString(50, 780, "Aarav Sharma")
    c.drawString(50, 760, "New Delhi, India | aarav.sharma@example.org | +91-9000000000")
    c.drawString(50, 730, "EDUCATION")
    c.drawString(50, 712, "M.Sc. Bioinformatics, Sample University (2025)")
    c.drawString(50, 680, "SKILLS")
    c.drawString(50, 662, "Python, R, Linux, NGS, RNA-Seq, Variant Calling, SQL")
    c.drawString(50, 630, "PROJECTS")
    c.drawString(50, 612, "Built automated clinical exome QC and variant annotation pipeline.")
    c.save()
    return path


def _make_settings(tmp_path: Path, cv_path: Path) -> Settings:
    st = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        drafts_dir=tmp_path / "data" / "drafts",
        exports_dir=tmp_path / "data" / "exports",
        logs_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "applications.db",
        cv_cache_path=tmp_path / "data" / "cv_cache.json",
        review_xlsx_path=tmp_path / "data" / "shortlist.xlsx",
        audit_csv_path=tmp_path / "data" / "audit.csv",
        cv_path=cv_path,
        dry_run=True,
        gemini_api_key="",
        enable_mx_check=False,
    )
    st.ensure_dirs()
    return st


def test_cv_parser_and_generalized_drafter(tmp_path: Path) -> None:
    cv_path = _make_sample_cv(tmp_path / "Sample_CV.pdf")
    h1 = compute_file_sha256(cv_path)
    profile = parse_cv(cv_path, tmp_path / "cv_cache.json")
    assert h1 == compute_file_sha256(cv_path)
    assert "Aarav Sharma" in profile.full_name

    settings = _make_settings(tmp_path, cv_path)
    drafter = OutreachDrafter(settings, profile)
    opp = OpportunityRecord(
        dedupe_key=make_dedupe_key("BioLabs India", "Junior Bioinformatician"),
        track="private_job",
        organization="BioLabs India",
        role_or_research_area="Junior Bioinformatician",
        contact_name="HR Team",
        contact_email="hr@biolabs.example",
        location="Noida",
        source_url="https://biolabs.example/careers",
    )
    draft, _ = drafter.draft_email(opp)
    assert "Aarav Sharma" in draft.body
    assert "Sample University" in draft.body or "Bioinformatics" in draft.body


def test_anti_hallucination_email_gate() -> None:
    text = "Send resume to careers [at] genomics [dot] in. Ignore noreply@example.com."
    cands = extract_emails_from_text(text)
    assert "careers@genomics.in" in cands
    assert "noreply@example.com" not in cands

    ok, norm, _ = verify_extracted_email("careers@genomics.in", text, cands, enable_mx_check=False)
    assert ok is True and norm == "careers@genomics.in"

    ok_fake, _, _ = verify_extracted_email("guessed_hr@genomics.in", text, cands, enable_mx_check=False)
    assert ok_fake is False


def test_dry_run_lock_and_unaltered_attachment_and_exports(tmp_path: Path) -> None:
    cv_path = _make_sample_cv(tmp_path / "Sample_CV.pdf")
    settings = _make_settings(tmp_path, cv_path)
    store = ApplicationStore(settings.db_path)

    rec = OpportunityRecord(
        dedupe_key=make_dedupe_key("GenomicsCo", "Genome Analyst"),
        track="private_job",
        organization="GenomicsCo",
        role_or_research_area="Genome Analyst",
        contact_email="hr@genomicsco.example",
        source_url="https://genomicsco.example/careers",
        status="drafted",
        approval_status="YES",
        email_subject="Application for Genome Analyst - Aarav Sharma",
        email_body="Dear HR Team,\n\nAttached is my CV.\n\nBest regards,\nAarav Sharma",
    )
    store.save_opportunity(rec)

    msg = build_email_message(
        sender_name="Aarav Sharma",
        sender_email="aarav@gmail.com",
        recipient_email="hr@genomicsco.example",
        subject=rec.email_subject,
        body=rec.email_body,
        cv_path=cv_path,
    )
    assert msg["Date"] and msg["Message-ID"] and msg["Reply-To"] == "aarav@gmail.com"
    atts = list(msg.iter_attachments())
    assert len(atts) == 1
    assert atts[0].get_payload(decode=True) == cv_path.read_bytes()

    mailer = SafeGmailMailer(settings, store)
    with patch("smtplib.SMTP_SSL") as mock_smtp:
        summary = mailer.send_approved_drafts(live=True)
        mock_smtp.assert_not_called()
        assert summary["sent"] == 0
        assert summary["dry_run_simulated"] == 1

    # Verify PDF, DOCX, and XLSX exports build cleanly
    rows = store.list_opportunities()
    assert export_excel(rows, tmp_path / "out.xlsx").stat().st_size > 1000
    assert export_docx(rows, tmp_path / "out.docx", "Aarav Sharma").stat().st_size > 1000
    assert export_pdf(rows, tmp_path / "out.pdf", "Aarav Sharma").stat().st_size > 1000


def test_web_app_endpoints_and_stateless_vercel_flow(tmp_path: Path) -> None:
    import api.index as vercel_entry

    client = TestClient(vercel_entry.app)

    # /health probe & security headers
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"
    assert r_health.headers.get("x-content-type-options") == "nosniff"
    assert r_health.headers.get("x-frame-options") == "DENY"

    # Pages
    r_home = client.get("/")
    assert r_home.status_code == 200 and "OutreachOS" in r_home.text
    r_guide = client.get("/guide")
    assert r_guide.status_code == 200 and "aistudio.google.com" in r_guide.text and "apppasswords" in r_guide.text
    assert client.get("/privacy").status_code == 200

    # Reject fake non-PDF file masquerading as .pdf
    r_bad_pdf = client.post("/api/parse-cv", files={"file": ("fake.pdf", b"NOT_A_PDF", "application/pdf")})
    assert r_bad_pdf.status_code == 400

    # Upload valid synthetic CV -> returns cv_summary, cv_profile, unaltered base64 bytes
    cv_path = _make_sample_cv(tmp_path / "Aarav_CV.pdf")
    with cv_path.open("rb") as f:
        r_up = client.post("/api/parse-cv", files={"file": ("Aarav_CV.pdf", f, "application/pdf")})
    assert r_up.status_code == 200
    up_json = r_up.json()
    assert "Aarav Sharma" in up_json["cv_summary"]["full_name"]
    cv_profile = up_json["cv_profile"]
    cv_b64 = up_json["cv_b64"]

    # Curated Gemini model dropdown endpoint (GET & POST)
    r_models = client.post("/api/models", json={"gemini_api_key": "", "selected": "gemini-3.5-flash-lite"})
    assert r_models.status_code == 200
    assert "gemini-3.5-flash-lite" in [m["id"] for m in r_models.json()["models"]]

    # Live MX check endpoint (mocked)
    with patch("web_app.resolve_mx", return_value=["mx.example.com"]):
        r_mx = client.post("/api/verify-mx", json={"email": "hr@testbio.example"})
        assert r_mx.status_code == 200 and r_mx.json()["mx_host"] == "mx.example.com"

    # Stateless /api/draft-one (custom Job Title/Topic grounded in CV)
    r_draft = client.post(
        "/api/draft-one",
        json={
            "cv_profile": cv_profile,
            "organization": "Apex Genomics Labs",
            "role": "Clinical Genomics Analyst",
            "contact_email": "tester@example.com",
            "subject_prefix": "[Test 1/5] ",
        },
    )
    assert r_draft.status_code == 200
    draft_json = r_draft.json()
    assert "[Test 1/5]" in draft_json["subject"]
    assert "Clinical Genomics Analyst" in draft_json["subject"]
    assert "Aarav Sharma" in draft_json["body"]

    # Follow-up drafting for already-sent applications
    r_fu = client.post(
        "/api/draft-one",
        json={
            "cv_profile": cv_profile,
            "organization": "Apex Genomics Labs",
            "role": "Clinical Genomics Analyst",
            "contact_email": "tester@example.com",
            "is_followup": True,
            "followup_number": 1,
            "previous_subject": "Application for Clinical Genomics Analyst - Aarav Sharma",
        },
    )
    assert r_fu.status_code == 200
    assert r_fu.json()["subject"].lower().startswith("follow-up:")
    assert "follow up" in r_fu.json()["body"].lower()

    # Stateless /api/send-one — Dry-Run never calls SMTP
    with patch("web_app.transmit_gmail_smtp") as mock_smtp:
        r_dry = client.post(
            "/api/send-one",
            json={
                "recipient_email": "tester@example.com",
                "subject": draft_json["subject"],
                "body": draft_json["body"],
                "cv_b64": cv_b64,
                "cv_filename": "Aarav_CV.pdf",
                "dry_run": True,
            },
        )
        assert r_dry.status_code == 200 and r_dry.json()["dry_run"] is True
        mock_smtp.assert_not_called()

    # Stateless /api/send-one — Live sends exact unaltered CV PDF bytes via Gmail SMTP (465->587)
    with patch("web_app.transmit_gmail_smtp") as mock_smtp:
        r_live = client.post(
            "/api/send-one",
            json={
                "gmail_address": "u@gmail.com",
                "gmail_app_password": "abcd efgh ijkl mnop",
                "sender_name": "Aarav Sharma",
                "recipient_email": "tester@example.com",
                "subject": draft_json["subject"],
                "body": draft_json["body"],
                "cv_b64": cv_b64,
                "cv_filename": "Aarav_CV.pdf",
                "dry_run": False,
            },
        )
        assert r_live.status_code == 200 and r_live.json()["cv_attached"] is True
        assert mock_smtp.call_count == 1
        sent_msg = mock_smtp.call_args.kwargs["msg"]
        atts = list(sent_msg.iter_attachments())
        assert len(atts) == 1 and atts[0].get_payload(decode=True) == cv_path.read_bytes()

    # Zero-key chat fallback works cleanly
    r_chat = client.post("/api/chat", data={"message": "summary"})
    assert r_chat.status_code == 200
    assert "Zero-API-Key Mode" in r_chat.json()["reply"]

    # Verify Vercel rewrite path restoration (GET / and POST /api/parse-cv via /api/index?__vpath=...)
    r_vhome = client.get("/api/index?__vpath=/")
    assert r_vhome.status_code == 200 and "OutreachOS" in r_vhome.text
    r_vguide = client.get("/api/index?__vpath=/guide")
    assert r_vguide.status_code == 200 and "aistudio.google.com" in r_vguide.text
    with cv_path.open("rb") as f:
        r_vup = client.post("/api/index?__vpath=/api/parse-cv", files={"file": ("Aarav_CV.pdf", f, "application/pdf")})
    assert r_vup.status_code == 200 and "Aarav Sharma" in r_vup.json()["cv_summary"]["full_name"]

    # Stateless exports (PDF, DOCX, XLSX)
    sample_jobs = [
        {
            "id": 1,
            "status": "drafted",
            "organization": "TestBio",
            "role": "Analyst",
            "email": "hr@testbio.example",
            "location": "Delhi NCR",
            "salary": "Rs. 45,000/mo",
        }
    ]
    for fmt in ("pdf", "docx", "xlsx"):
        r_exp = client.post(f"/api/export/{fmt}", json={"candidate_name": "Aarav Sharma", "jobs": sample_jobs})
        assert r_exp.status_code == 200 and len(r_exp.content) > 500


def test_regression_audit_no_nameerror(monkeypatch):
    import imaplib
    from src.gmail_audit import audit_gmail_inbox

    class FakeIMAP:
        def __init__(self, *a, **k): pass
        def login(self, *a): return "OK", []
        def select(self, *a, **k): return "NO", []
        def logout(self): pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    res = audit_gmail_inbox(gmail_address="u@gmail.com", gmail_app_password="x", sent_emails=[{"email": "a@b.com"}])
    assert res["total_sent_tracked"] == 1


def test_regression_auth_error_not_retried(monkeypatch):
    import smtplib
    from src import mailer

    calls = {"n": 0}

    class FakeSSL:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a):
            calls["n"] += 1
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)
    msg = mailer.build_email_message(sender_name="A", sender_email="u@gmail.com", recipient_email="r@x.com", subject="s", body="b")
    try:
        mailer.transmit_gmail_smtp(gmail_address="u@gmail.com", gmail_app_password="p", msg=msg)
        assert False
    except smtplib.SMTPAuthenticationError:
        pass
    assert calls["n"] == 1
