# 🚀 OutreachOS — AI Job Application Agent (Vercel Web App + Local CLI)

<p align="center">
  <a href="https://vercel.com/new/clone?repository-url=https://github.com/Faizrgb/ai-job-application-agent" target="_blank">
    <img src="https://vercel.com/button" alt="Deploy with Vercel" height="40" />
  </a>
</p>

A **$0-cost, 100% stateless, bring-your-own-key, approve-before-send** AI Job & Research Application Agent built by [@Faizrgb](https://github.com/Faizrgb). Runs natively on **Vercel Hobby Free** (open Gmail SMTP ports `465/587`, instant 20-second auto-deploys) as well as locally on Windows/macOS/Linux or Samsung Termux.

---

## ✨ Key Features & Safety Guardrails
- **100% Stateless & Private:** Zero user credentials, API keys, CVs, or jobs are ever stored on any server — volatile keys stay in your browser's `sessionStorage` and vanish when you close the tab or click **Clear Session & Keys**.
- **Direct Gmail SMTP (`465` SSL → `587` STARTTLS Fallback):** Works natively on Vercel Free without third-party email relays; attaches your raw PDF CV bytes completely unaltered.
- **Live Google AI Studio Model Dropdown:** Paste your own free Gemini API key (`aistudio.google.com/apikey`) to auto-fetch live chat models (automatically filters out image/embedding models).
- **Plain-English AI Copilot + LinkedIn Screenshot Vision:** Chat naturally or upload a LinkedIn job screenshot from your phone; Gemini extracts company, role, salary, and literal email/form link, verifies DNS MX records, and adds openings to your shortlist.
- **Zero-API-Key Mode Included:** Works at `$0` even without a Gemini API key (clean CV-based templates + DNS MX verification + Sample Delivery Test + Fast Gmail IMAP Audit + PDF/Word/Excel downloads).
- **Account Safety:** Defaults to `DRY_RUN=True`, configurable daily cap (`1–40/day`, default `20/day`), randomized `35–75s` delays between live sends, instant **Stop** button, and duplicate blocking.

---

## ⚡ Option 1: Deploy Live on Vercel Free (30 Seconds, $0, No Credit Card)
1. Click the **Deploy with Vercel** button above (or open [vercel.com/new](https://vercel.com/new) → import `Faizrgb/ai-job-application-agent`).
2. Leave all build settings default (Vercel auto-reads `vercel.json` and `api/index.py`).
3. Click **Deploy** — live in ~30 seconds with instant auto-deploy on every GitHub push!

---

## 💻 Option 2: Run Locally on Laptop or Samsung Termux
```bash
git clone https://github.com/Faizrgb/ai-job-application-agent.git
cd ai-job-application-agent
pip install -r requirements.txt

# Windows PowerShell:
$env:LOCAL_MODE="true"; python web_app.py

# macOS / Linux / Samsung Termux:
LOCAL_MODE=true python web_app.py
```
Open Chrome at **`http://127.0.0.1:8080`**.

---

## 🔑 Getting Your Free Keys (2 Minutes, $0)
1. **Free Gemini API Key (Optional):** [aistudio.google.com/apikey](https://aistudio.google.com/apikey) → **Create API key** (no credit card needed).
2. **16-Character Gmail App Password:** [myaccount.google.com/security](https://myaccount.google.com/security) → Enable **2-Step Verification** → [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) → Create `JobAgent` → Copy the 16-character password.
