# 🌅 Morning Market Briefing Bot — Detailed Setup Guide

This walks through setup step by step. If you just want the short version, see the [README](README.md).

---

## Step 1 — Install Python
Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/).
On Windows, the easiest route is the **Microsoft Store** ("Python 3.12").
Verify it worked:
```
python --version
```

## Step 2 — Install dependencies
From inside the project folder:
```
pip install -r requirements.txt
```

## Step 3 — Get your free API keys

**Groq (the AI model):**
1. Go to [console.groq.com](https://console.groq.com) and sign up (no credit card).
2. Create an API key (starts with `gsk_...`).

**Apify (reads X/Twitter):**
1. Go to [console.apify.com](https://console.apify.com) and sign up.
2. Settings → **API & Integrations** → copy your **Personal API token** (`apify_api_...`).
3. In the Apify Store, open the tweet scraper actor referenced in `bot.py` (`APIFY_ACTOR_ID`) and click **Try for free** once so your account can call it.

## Step 4 — Create your `.env` file
Copy the template and fill in your values:
```
cp .env.example .env     # Windows: copy .env.example .env
```
Edit `.env`:
```
GMAIL_ADDRESS=yourname@gmail.com
GROQ_API_KEY=gsk_your_key
APIFY_API_TOKEN=apify_api_your_token
```
This file is git-ignored — your secrets stay on your machine.

## Step 5 — Set up Gmail sending

The bot sends email through the Gmail API.

1. In [Google Cloud Console](https://console.cloud.google.com), create a project.
2. Search **Gmail API** → **Enable**.
3. **APIs & Services → Credentials → Create Credentials → OAuth client ID**.
   - If asked, configure the consent screen (External), and add your Gmail as a test user.
   - Application type: **Desktop app**.
4. **Download JSON** and save it as `gmail_credentials.json` in the project folder.
5. **Recommended:** On the OAuth consent screen, set publishing status to **In production**. Otherwise your login token expires about every 7 days and you'll have to re-authorize.

## Step 6 — Pick your accounts
Open `bot.py` and edit the `ACCOUNTS` list. Replace the example handles with the X accounts you want, and set each one's priority tier (`VERY IMPORTANT`, `IMPORTANT`, or `GOOD`).

## Step 7 — First run (also does Gmail login)
```
python bot.py --now
```
A browser window opens → sign in → **Allow**. This creates `gmail_token.json` and sends a test email immediately.

## Step 8 — Run it automatically every morning

**Windows (Task Scheduler):**
1. Open Task Scheduler → **Create Basic Task**.
2. Trigger: **Daily**, set your time (e.g. 7:00 AM).
3. Action: **Start a program**.
   - Program/script: the full path to `python.exe` (find it with `where.exe python`)
   - Add arguments: `bot.py --now`
   - Start in: the full path to the project folder
4. In the task's **Properties**:
   - General tab → "Run only when user is logged on" (avoids a password prompt)
   - Settings tab → check "Run task as soon as possible after a scheduled start is missed"

**Mac/Linux (cron):**
```
0 7 * * * cd /path/to/project && /usr/bin/python3 bot.py --now >> briefing_bot.log 2>&1
```

---

## Troubleshooting

**No posts found?**
Check `briefing_bot.log`. Look for the "Apify returned N raw tweets" line. If N is 0 or the rows look like placeholder/demo data, the scraper actor may be gated on the free plan.

**Gmail auth errors ("invalid_grant / token expired")?**
Delete `gmail_token.json` and run `python bot.py --now` to re-authorize. To stop this recurring, set the Google app to **In production** (Step 5).

**Missed the morning email?**
Usually the computer was asleep/offline at the scheduled time, or the token expired. The scheduler's "run if missed" option (Step 8) helps with the first.

**Request too large / rate limit?**
Lower the numbers in `tweets_per_tier` or `max_research_articles` in `bot.py` to send the AI less text.

---

## Files in this project

```
bot.py               ← Main program
requirements.txt     ← Python dependencies
.env.example         ← Template for your secrets (copy to .env)
.env                 ← Your real secrets (git-ignored, you create this)
gmail_credentials.json ← From Google (git-ignored, you add this)
gmail_token.json     ← Created on first login (git-ignored)
briefing_memory.db   ← Local history (git-ignored, auto-created)
README.md            ← Overview
SETUP_GUIDE.md       ← This file
```
