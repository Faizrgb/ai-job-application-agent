# AI IDE / Antigravity Agent Playbook

If you open this repository inside **Google Antigravity**, **Cursor**, or **Claude Code**, follow these non-negotiable operational guardrails:

1. **Unaltered CV Source of Truth:** Always parse the user's CV PDF (`CV_PATH` in `.env`) read-only and attach its exact raw bytes unchanged. Never fabricate skills, degrees, or exams.
2. **Zero Email Hallucination:** Never guess or invent an HR/PI email address. Every email MUST be literally extracted from an official current website, public circular, or verified recruiter post AND pass live DNS MX check (`8.8.8.8` / `1.1.1.1`). Skip portal-only roles rather than guessing.
3. **Approve-Before-Send:** Keep `DRY_RUN=True` locked on disk in `.env`. Never send live emails without explicit user confirmation of the exact shortlist.
4. **Gmail Account Safety:** Enforce `<= 20` cold emails/day with `60–120s` randomized delays and permanent SQLite deduplication (`src/storage.py`).
5. **Post-Send Verification:** Use `src/gmail_audit.py` (read-only IMAP) to surface bounces and HR replies accurately.
