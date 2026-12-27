# 🚀 AI Job Application Agent (Web App + CLI + Antigravity Playbook)

<p align="center">
  <a href="https://ai-job-application-agent-yzzc.onrender.com" target="_blank">
    <img src="https://img.shields.io/badge/%F0%9F%9A%80%20LAUNCH%20LIVE%20AI%20JOB%20AGENT-Open%20in%20Chrome%20(Phone%20%26%20Laptop)-0284c7?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Launch Live AI Job Agent" height="44" />
  </a>
  &nbsp;
  <a href="https://render.com/deploy?repo=https://github.com/Faizrgb/ai-job-application-agent" target="_blank">
    <img src="https://render.com/images/deploy-to-render-button.svg" alt="Deploy Your Own on Render" height="44" />
  </a>
</p>

> **👉 Direct Live Web App (Works on Samsung/iPhone & Laptop Chrome — Zero Download):**  
> **https://ai-job-application-agent-yzzc.onrender.com**

A **$0-cost, zero-password, approve-before-send** AI Job & Research Application Agent (**OutreachOS**) built by [@Faizrgb](https://github.com/Faizrgb). Anyone can open the live web app in Chrome (Phone or Laptop), click **Continue with Google** (official Google OAuth 2.0 — **never asks for your password** and **cannot read your inbox**), upload their own PDF CV, optionally paste their own free Gemini key, chat in plain English or upload LinkedIn screenshots, verify HR emails via live DNS MX, and send tailored outreach over HTTPS Port 443.

---

## ✨ Key Features & Safety Guardrails
- **Official "Continue with Google" (Zero Passwords):** Authenticates directly on `accounts.google.com` using Send-Only Gmail permission (`gmail.send` over HTTPS Port 443 — works 100% on Render Free Tier with zero SMTP port blocks and zero CASA audit cost).
- **100% Multi-User Isolated & Ephemeral:** Every browser gets an isolated `HttpOnly` session with RAM-only tokens (auto-wiped on Sign Out or after 4 hours) — zero cross-user leakage and zero secrets in Git.
- **Plain-English AI Chat + LinkedIn Screenshot Reader:** Chat naturally or upload a LinkedIn job screenshot from your phone gallery; Gemini extracts company, role, salary, and literal email/form link, checks DNS MX records (`8.8.8.8` / `1.1.1.1`), and adds verified openings to your shortlist.
- **Zero-API-Key Mode Included:** Works at `$0` even without a Gemini API key (clean CV-based templates + DNS MX verification + Gmail sending + Sample Delivery Test + PDF/Word/Excel downloads).
- **Zero Hallucination & Unaltered CV:** Never invents emails; attaches your raw PDF CV bytes completely unchanged.
- **Gmail Account Protection:** Defaults to `DRY_RUN=True`, configurable daily cap (`1–40/day`, default `20/day`), randomized human-like delays, non-blocking background send with live Stop button, and permanent deduplication.
- **1-Click Downloadable Reports:** Export your tracked jobs anytime as **PDF (`.pdf`)**, **Word (`.docx`)**, or **Excel (`.xlsx`)**.

---

## 🌐 Option 1: Host Live for Free on Render (Zero Credit Card — Chrome Link for Any Phone/PC)
1. Click the **"Deploy to Render"** button at the top of this README (or go to [dashboard.render.com](https://dashboard.render.com) → **New +** → **Web Service** → connect `Faizrgb/ai-job-application-agent`).
2. Render automatically reads `render.yaml` & `Dockerfile` on the **Free** plan (`$0`, no card needed) and gives you a live HTTPS link:  
   `https://ai-job-application-agent.onrender.com`
3. Open that link on **Samsung Chrome, iPhone, or any laptop** — zero download needed!

---

## 💻 Option 2: Run Locally on Laptop (Windows / macOS / Linux)
```bash
git clone https://github.com/Faizrgb/ai-job-application-agent.git
cd ai-job-application-agent
python -m venv .venv

# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env

# Launch Chrome Web App locally (auto-opens http://127.0.0.1:8080):
# Windows PowerShell:
$env:LOCAL_MODE="true"; python web_app.py
# macOS / Linux:
# LOCAL_MODE=true python web_app.py
```

---

## 📱 Option 3: Run Natively on Samsung / Android Phone (Termux — $0)
1. Install **Termux** from **F-Droid** *(not the outdated Play Store version)*.
2. Run:
```bash
pkg update && pkg upgrade -y
pkg install python git libxml2 libxslt -y
git clone https://github.com/Faizrgb/ai-job-application-agent.git
cd ai-job-application-agent
pip install -r requirements.txt
LOCAL_MODE=true python web_app.py
```
3. Open **Chrome / Samsung Internet** on your phone → go to **`http://127.0.0.1:8080`**.

---

## 🔑 Getting Your Own Free Keys (2 Minutes, $0)
1. **Free Gemini API Key (Optional):** [aistudio.google.com/apikey](https://aistudio.google.com/apikey) → Create API key (**do NOT attach a billing card** — stays `$0` permanently).
2. **Gmail App Password:** [myaccount.google.com/security](https://myaccount.google.com/security) → Enable **2-Step Verification** → Search **App Passwords** → Create `JobAgent` → Copy the 16-character password.
