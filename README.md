# OutreachOS — AI Job, Internship & Research Application Agent

<p align="center">
  <a href="https://jobseeker-rosy-two.vercel.app" target="_blank">
    <img src="https://img.shields.io/badge/LAUNCH%20LIVE%20APP-Open%20OutreachOS%20on%20Vercel-10b981?style=for-the-badge&logo=vercel&logoColor=white" alt="Launch Live App" height="40" />
  </a>
  &nbsp;
  <a href="https://vercel.com/new/clone?repository-url=https://github.com/Faizrgb/ai-job-application-agent" target="_blank">
    <img src="https://vercel.com/button" alt="Deploy Your Own on Vercel" height="40" />
  </a>
</p>

> **Live Web App:** https://jobseeker-rosy-two.vercel.app

A **$0-cost, stateless, bring-your-own-key** AI career outreach agent built by [@Faizrgb](https://github.com/Faizrgb) — runs natively on **Vercel Free** (instant auto-deploy, open Gmail SMTP ports `465/587`), desktop Chrome, and mobile browsers.

---

## Core Capabilities

| Feature | What It Does |
|---|---|
| **CV-Grounded Drafting** | Upload your PDF CV once — parsed read-only and attached **completely unaltered** to every email. |
| **AI Career Copilot** | Upload your CV PDF or a LinkedIn job screenshot directly in chat to discover matching **jobs, internships & research openings** with live DNS MX email verification. |
| **Voice Typing & Hands-Free Voice** | Built-in `$0` mic button for voice typing + separate **Hands-Free Voice Mode** (speak naturally, hear spoken replies back like ChatGPT Voice). |
| **Safe Direct Gmail Outreach** | Live Gemini model dropdown (`aistudio.google.com/apikey`), Dry-Run lock (`ON` by default), Sample Delivery Test (`1–10` emails), daily cap (`20` default / `40` max), randomized `35–75s` delays, and instant **Stop**. |
| **Inbox Audit & Reports** | Fast read-only Gmail IMAP bounce/reply scanner + 1-click **PDF**, **Word (`.docx`)**, and **Excel (`.xlsx`)** exports. |
| **100% Private & Stateless** | Zero server databases — credentials stay strictly in browser `sessionStorage` and vanish when you close the tab or click **Clear Session & Keys**. |

---

## Quick Start

### 1. Deploy Free on Vercel (30 Seconds, No Card)
Click **Deploy with Vercel** above (or import `Faizrgb/ai-job-application-agent` at [vercel.com/new](https://vercel.com/new)) → keep defaults → **Deploy**.

### 2. Run Locally (Windows / macOS / Linux / Termux)
```bash
git clone https://github.com/Faizrgb/ai-job-application-agent.git
cd ai-job-application-agent
pip install -r requirements.txt

# Windows PowerShell
$env:LOCAL_MODE="true"; python web_app.py

# macOS / Linux / Termux
LOCAL_MODE=true python web_app.py
```
Open **`http://127.0.0.1:8080`**.

---

## Free Keys Setup (2 Minutes, `$0`)
- **Gemini API Key (Optional):** [aistudio.google.com/apikey](https://aistudio.google.com/apikey) → **Create API key** *(no billing card required; works in Zero-Key template mode without it)*.
- **16-Char Gmail App Password:** Enable 2-Step Verification at [myaccount.google.com/security](https://myaccount.google.com/security) → create `JobAgent` at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
