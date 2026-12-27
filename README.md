---
title: AI Job Application Agent
emoji: 🚀
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
---

# 🚀 AI Job Application Agent (Live Web App + CLI + Antigravity Playbook)

<p align="center">
  <a href="https://faizrgb-ai-job-application-agent.hf.space" target="_blank">
    <img src="https://img.shields.io/badge/%F0%9F%9A%80%20LAUNCH%20LIVE%20WEB%20APP-Open%20in%20Chrome%20(No%20Install)-0284c7?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Launch Live AI Job Agent" height="44" />
  </a>
  &nbsp;
  <a href="https://huggingface.co/spaces/faizrgb/ai-job-application-agent" target="_blank">
    <img src="https://img.shields.io/badge/%F0%9F%A4%97%20Hugging%20Face-Live%20Space-f59e0b?style=for-the-badge" alt="Hugging Face Space" height="44" />
  </a>
</p>

> **👉 Direct Full-Screen Web App Link (Works on Phone & Laptop Chrome — Zero Download):**  
> **https://faizrgb-ai-job-application-agent.hf.space**

A **$0-cost, bring-your-own-key, approve-before-send** AI Job & Research Application Agent built by [@Faizrgb](https://github.com/Faizrgb). Anyone can open the live link directly in Chrome, upload their own PDF CV, paste **their own** free Gemini API key + Gmail App Password (kept in volatile session RAM only — never shared or saved on the server), chat in plain English or upload LinkedIn screenshots, verify HR emails via live DNS MX, and send tailored outreach safely.

---

## ✨ Key Features & Safety Guardrails
- **100% Bring-Your-Own-Key & Multi-User Isolated:** Every browser gets an isolated `HttpOnly` session with its own temporary workspace and RAM-only credentials — zero cross-user leakage and zero secrets in Git.
- **Plain-English AI Chat + LinkedIn Screenshot Reader:** Chat naturally or upload a LinkedIn job screenshot from your phone gallery; Gemini extracts company, role, salary, and literal email/form link, checks DNS MX records (`8.8.8.8` / `1.1.1.1`), and adds verified openings to your shortlist.
- **Zero-API-Key Mode Included:** Works at `$0` even without a Gemini API key (clean CV-based templates + DNS MX verification + Gmail SMTP sending + Bounce Audit + PDF/Word/Excel downloads).
- **Zero Hallucination & Unaltered CV:** Never invents emails; attaches your raw PDF CV bytes completely unchanged.
- **Gmail Account Protection:** Defaults to `DRY_RUN=True`, caps sends at **`<= 20/day`**, enforces `60–120s` randomized spacing, deduplicates permanently in SQLite, and includes a read-only **Gmail IMAP Bounce & HR Reply Scanner**.
- **1-Click Downloadable Reports:** Export your tracked jobs anytime as **PDF (`.pdf`)**, **Word (`.docx`)**, or **Excel (`.xlsx`)**.

---

## 🌐 Option 1: Use Instantly in Chrome (Samsung / iPhone / Laptop — Zero Install)
1. Click **[🚀 LAUNCH LIVE WEB APP](https://faizrgb-ai-job-application-agent.hf.space)**.
2. In **Tab 1 (Setup)**: Upload your `CV.pdf`, paste your own free Gemini API key (optional) + Gmail App Password.
3. In **Tab 2 (AI Chat & Screenshot)**: Type in English or upload a LinkedIn job screenshot.
4. In **Tab 3 (Jobs & Send)**: Tick exact verified rows → **Draft** → review preview → uncheck `Dry-Run` when ready → **Send**.
5. In **Tab 4 (Gmail Audit & Exports)**: Scan for bounces/replies and download **PDF / Word / Excel**.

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
