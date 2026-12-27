"""Pydantic data models shared across discovery, extraction, storage, drafting, and sending."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


TrackType = Literal["private_job", "govt_project", "faculty_pi"]

ApprovalStatus = Literal["PENDING", "YES", "NO"]

RecordStatus = Literal[
    "discovered",
    "shortlisted",
    "drafted",
    "sent",
    "skipped_no_email",
    "skipped_low_pay",
    "skipped_net_mandatory",
    "skipped_expired",
    "skipped_irrelevant",
    "duplicate",
    "failed",
]


class CVProfile(BaseModel):
    """Structured factual representation parsed directly from the candidate's PDF CV."""

    sha256: str
    full_name: str
    location: str
    phone: str
    email: str
    linkedin: str
    github: str
    summary: str
    education: list[str] = Field(default_factory=list)
    projects_and_research: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    publications: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    research_interests: list[str] = Field(default_factory=list)
    raw_text: str


class RawLead(BaseModel):
    """Unprocessed opportunity, vacancy circular, or faculty page returned by a discovery source."""

    source_name: str
    source_type: Literal["institute_crawl", "company_crawl", "rss", "api", "youtube", "web_search"]
    track_hint: Literal["private_job", "govt_project", "faculty_pi", "auto"] = "auto"
    title: str
    organization_hint: str = ""
    location_hint: str = ""
    source_url: str
    raw_text: str
    published_at: str = ""
    candidate_emails: list[str] = Field(default_factory=list)
    extra_metadata: dict[str, str] = Field(default_factory=dict)


class LLMExtractionResult(BaseModel):
    """Strict structured schema returned by Gemini for each candidate listing or faculty page."""

    track: TrackType = Field(
        description=(
            "Categorize strictly as: "
            "'private_job' (private biotech/genomics/consulting company), "
            "'govt_project' (official open project/research vacancy at an institute/university/CSIR/DBT/ICMR), or "
            "'faculty_pi' (faculty/professor/PI lab profile aligned with candidate's research for direct inquiry)."
        )
    )
    organization: str = Field(description="Official company, institute, or university name.")
    department_or_lab: str = Field(
        default="", description="Specific department, lab, division, or research group if stated."
    )
    role_or_research_area: str = Field(
        description="Exact job title (e.g., 'Project Associate-I', 'Bioinformatics Analyst') or PI's active research topic."
    )
    contact_name: str = Field(
        default="",
        description="Name of the HR contact, hiring manager, professor, or PI if literally mentioned; otherwise empty string.",
    )
    contact_email: str = Field(
        default="",
        description=(
            "Single best verifiable HR/recruiter/careers/PI email literally present in the provided text/candidate list. "
            "Leave empty string if none exists. NEVER guess or fabricate an email."
        ),
    )
    contact_phone_or_address: str = Field(
        default="",
        description="Physical office/lab address or phone number if literally present in the text; otherwise empty string.",
    )
    location: str = Field(
        default="", description="City/State/Country or 'Remote (India)' if mentioned."
    )
    salary_or_stipend: str = Field(
        default="Not disclosed",
        description="Exact stated salary/stipend/fellowship string (e.g. 'Rs. 31,000 + HRA', '5-7 LPA'), or 'Not disclosed'.",
    )
    pay_slab_notes: str = Field(
        default="",
        description=(
            "Standard pay-slab benchmark or review context (e.g., 'CSIR/DBT Project Associate-I non-NET: ~Rs. 25,000 + 27% HRA (~31.7k/mo in NCR); "
            "ICMR PTS-III: ~Rs. 28,000 + HRA (~35.5k/mo); typical entry-level band 4.5-6.5 LPA')."
        ),
    )
    estimated_monthly_inr: int | None = Field(
        default=None,
        description=(
            "Best conservative numeric monthly in-hand/gross INR integer ONLY if salary/stipend is explicitly stated "
            "(e.g. 38000 for 31k+HRA, 45000 for 5.4 LPA). Leave null if not disclosed."
        ),
    )
    net_gate_required: Literal["No", "Preferred", "Mandatory", "Not Specified"] = Field(
        default="Not Specified",
        description="Whether CSIR-NET / GATE / DBT-BET / JRF qualification is strictly mandatory for this role.",
    )
    is_fresher_eligible: bool = Field(
        default=True,
        description="False if role explicitly requires 3+ years experience, Ph.D. mandatory, or is a Senior/Lead/Manager role.",
    )
    deadline: str = Field(
        default="",
        description="Application deadline date in YYYY-MM-DD format if stated, 'Rolling', 'Active Lab', or empty string.",
    )
    open_status: Literal["Open", "Rolling", "Active Lab", "Expired", "Uncertain"] = Field(
        default="Uncertain",
        description="Whether the posting is currently open based on dates/deadlines in the text.",
    )
    is_relevant_to_cv: bool = Field(
        description=(
            "True if entry-level/junior/M.Sc.-eligible in Bioinformatics, Computational Biology, Clinical Genomics, "
            "AMR, Structural Biology, NGS/RNA-seq, or Life-Sciences Consulting/Analytics."
        )
    )
    is_high_value_project: bool = Field(
        default=False,
        description=(
            "True ONLY for govt_project or faculty_pi entries that strongly match candidate's research "
            "(AMR/E. coli/beta-lactamase, bioinformatics pipelines, NGS, structural biology/AlphaFold/docking) "
            "at a reputable research institute, even if stipend is lower or undisclosed."
        ),
    )
    base_fit_score: int = Field(
        ge=0,
        le=100,
        description="0-100 score estimating genuine eligibility and acceptance probability for the candidate.",
    )
    star_rating: float = Field(
        default=3.0,
        ge=1.0,
        le=5.0,
        description="Overall 1.0-5.0 star rating weighing institute/company reputation, pay slab, CV fit, and fresher acceptance probability.",
    )
    fit_reason: str = Field(
        description="1-2 concise sentences explaining why this fits (or doesn't fit) the candidate's CV."
    )
    key_requirements: str = Field(
        default="", description="Short summary of stated qualifications, skills, or project details."
    )


class OpportunityRecord(BaseModel):
    """Fully verified, scored opportunity persisted to SQLite and exported for human review."""

    id: int | None = None
    dedupe_key: str
    track: TrackType
    organization: str
    department_or_lab: str = ""
    role_or_research_area: str
    contact_name: str = ""
    contact_email: str = ""
    contact_phone_or_address: str = ""
    location: str = ""
    is_north_india: bool = False
    salary_or_stipend: str = "Not disclosed"
    pay_slab_notes: str = ""
    estimated_monthly_inr: int | None = None
    net_gate_required: str = "Not Specified"
    deadline: str = ""
    open_status: str = "Uncertain"
    is_high_value_project: bool = False
    fit_score: int = 0
    star_rating: float = 0.0
    fit_reason: str = ""
    key_requirements: str = ""
    source_name: str = ""
    source_type: str = ""
    source_url: str
    status: RecordStatus = "shortlisted"
    approval_status: ApprovalStatus = "PENDING"
    email_subject: str = ""
    email_body: str = ""
    draft_file: str = ""
    error_message: str = ""
    discovered_at: str = ""
    updated_at: str = ""
    sent_at: str = ""


class DraftedEmail(BaseModel):
    """Structured output returned by Gemini when drafting an outreach email."""

    subject: str = Field(description="Concise, specific email subject line (no clickbait).")
    body: str = Field(
        description=(
            "Plain-text email body (120-180 words), natural and human-sounding, strictly factual to CV, "
            "ending with candidate's clean signature."
        )
    )
