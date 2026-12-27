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


def test_web_app_endpoints_and_session_isolation(tmp_path: Path) -> None:
    client = TestClient(app)

    # Zero-session /health probe & security headers
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"
    assert r_health.headers.get("x-content-type-options") == "nosniff"
    assert r_health.headers.get("x-frame-options") == "DENY"

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "OutreachOS" in r_home.text

    r_state = client.get("/api/state")
    assert r_state.status_code == 200
    assert r_state.headers.get("cache-control") == "no-store"
    data = r_state.json()
    assert data["dry_run"] is True
    assert data["has_gemini_key"] is False

    # Reject fake non-PDF file masquerading as .pdf
    r_bad_pdf = client.post("/api/upload-cv", files={"file": ("fake.pdf", b"NOT_A_PDF", "application/pdf")})
    assert r_bad_pdf.status_code == 400

    # Upload valid synthetic CV
    cv_path = _make_sample_cv(tmp_path / "Aarav_CV.pdf")
    with cv_path.open("rb") as f:
        r_up = client.post("/api/upload-cv", files={"file": ("Aarav_CV.pdf", f, "application/pdf")})
    assert r_up.status_code == 200
    assert "Aarav Sharma" in r_up.json()["cv_summary"]["full_name"]

    # Zero-key chat fallback works cleanly
    r_chat = client.post("/api/chat", data={"message": "summary"})
    assert r_chat.status_code == 200
    assert "Zero-API-Key Mode" in r_chat.json()["reply"]

    # Dedicated /guide & /privacy pages (zero Google Cloud Console clutter)
    r_guide = client.get("/guide")
    assert r_guide.status_code == 200
    assert "Brevo" in r_guide.text and "aistudio.google.com" in r_guide.text
    assert client.get("/privacy").status_code == 200

    # Curated Gemini model dropdown endpoint (live AI Studio fetch stays active!)
    r_models = client.get("/api/models")
    assert r_models.status_code == 200
    model_ids = [m["id"] for m in r_models.json()["models"]]
    assert "gemini-3.5-flash-lite" in model_ids

    # Paste free Brevo Email API Key (zero Google password!) -> Sample test send over HTTPS 443
    r_brevo_setup = client.post(
        "/api/setup",
        json={"gmail_address": "aarav@gmail.com", "brevo_api_key": "xkeysib-demo-key", "daily_send_limit": 40},
    )
    assert r_brevo_setup.status_code == 200
    assert r_brevo_setup.json()["daily_send_limit"] == 40
    assert client.post("/api/setup", json={"daily_send_limit": 99}).json()["daily_send_limit"] == 40
    assert client.get("/api/state").json()["has_brevo_key"] is True

    with patch("web_app.send_via_brevo_api", return_value={"messageId": "<123>"}) as mock_brevo, patch("web_app.time.sleep"):
        r_brevo_test = client.post(
            "/api/test-send",
            json={"test_email": "tester@example.com", "topic": "Clinical Genomics Analyst", "count": 3},
        )
        assert r_brevo_test.status_code == 200
        res_json = r_brevo_test.json()
        assert res_json["transport"] == "brevo_api"
        assert res_json["sent"] == 3
        assert res_json["topic"] == "Clinical Genomics Analyst"
        assert res_json["cv_attached"] is True
        assert "Clinical Genomics Analyst" in res_json["details"][0]["subject"]
        assert "Aarav Sharma" in res_json["details"][0]["body"]
        assert mock_brevo.call_count == 3
        assert mock_brevo.call_args.kwargs["cv_path"] is not None

    # Audit respects Zero-Password Privacy Mode
    r_audit = client.post("/api/gmail-audit")
    assert r_audit.status_code == 200
    assert r_audit.json()["mode"] == "api_key_privacy"

    # Add job (mocked MX) -> Draft -> Dry-Run send -> Export PDF/DOCX/XLSX -> Delete unsent job
    with patch("web_app.resolve_mx", return_value=["mx.example.com"]):
        r_add = client.post("/api/jobs/add", json={"organization": "TestBio", "role": "Analyst", "contact_email": "hr@testbio.example"})
        assert r_add.status_code == 200
        jid = r_add.json()["id"]

    r_draft = client.post("/api/jobs/draft", json={"ids": [jid]})
    assert r_draft.status_code == 200
    assert r_draft.json()["drafted"] == 1

    r_send = client.post("/api/jobs/send", json={"ids": [jid]})
    assert r_send.status_code == 200
    assert r_send.json()["summary"]["dry_run_simulated"] == 1

    for fmt in ("pdf", "docx", "xlsx"):
        r_exp = client.get(f"/api/export/{fmt}")
        assert r_exp.status_code == 200 and len(r_exp.content) > 500

    r_del = client.delete(f"/api/jobs/{jid}")
    assert r_del.status_code == 200

    # Clean up test session
    assert client.post("/api/reset-session").status_code == 200
