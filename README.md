# 🌅 Morning Market Briefing Bot

A small Python bot that reads what a handful of expert investors post on X (Twitter) each morning, has an AI summarize it in plain English, and emails you a briefing before the market opens. Built so you don't have to read hundreds of dense finance posts yourself — the bot reads them and explains what matters.

I built this as a beginner programmer to help me learn from experienced investors whose posts I couldn't always understand. It went through a lot of real-world debugging along the way (see [What I learned](#what-i-learned)).

---

## What it does

Every morning at a time you choose, the bot:

1. **Reads X posts** — pulls the last 24 hours of posts from a list of accounts you pick, weighted by how much you trust each one.
2. **Reads research sites** — grabs recent headlines from a few tech/semiconductor news sources.
3. **Writes a briefing** — feeds everything to an AI model with instructions to skip the noise, explain jargon simply, and never make up numbers.
4. **Emails it to you** — formats the summary into a clean email with a "bullish tickers" watchlist and sends it to your inbox.
5. **Remembers** — keeps a small local history of past summaries for context.

---

## How it works

Three stages, three services:

```
   Apify              Groq (LLM)            Gmail API
 ─────────►  reads   ─────────►  writes   ─────────►  sends
 X posts +           a plain-English       the briefing
 news sites          summary               to your inbox
```

- **Apify** handles reading X without the expensive official API.
- **Groq** runs a free large language model (Llama 3.3) that writes the summary.
- **Gmail API** sends the finished email to yourself.
- A small **SQLite** file stores past summaries so nothing is re-reported.

All the secret keys live in a local `.env` file that is never committed.

---

## Setup

### 1. Install Python 3.11+
Download from [python.org](https://www.python.org/downloads/).

### 2. Install the dependencies
```bash
pip install -r requirements.txt
```

### 3. Add your keys
Copy the example env file and fill in your own values:
```bash
cp .env.example .env
```
Then open `.env` and add:
- **`GMAIL_ADDRESS`** — the Gmail address you want the briefing sent to/from
- **`GROQ_API_KEY`** — free from [console.groq.com](https://console.groq.com)
- **`APIFY_API_TOKEN`** — from [console.apify.com](https://console.apify.com) (Settings → API & Integrations)

### 4. Set up Gmail access
The bot sends email through the Gmail API, which needs a one-time Google setup:
1. In [Google Cloud Console](https://console.cloud.google.com), create a project and enable the **Gmail API**.
2. Create an **OAuth Client ID** (type: *Desktop app*).
3. Download the credentials JSON and save it as `gmail_credentials.json` in the project folder.
4. On first run, a browser window will ask you to authorize — this creates `gmail_token.json` automatically.

> **Tip:** In the Google Cloud OAuth consent screen, set the app's publishing status to **"In production"** so your login token doesn't expire every 7 days.

### 5. Pick your accounts
Open `bot.py` and edit the `ACCOUNTS` list — replace the example handles with the X accounts you want to follow and set each one's priority tier.

### 6. Run it
```bash
python bot.py --now      # run once right now (also used for first-time Gmail login)
python bot.py            # start the scheduler (sends daily at your chosen time)
```

To run automatically every morning, use your OS scheduler (Windows Task Scheduler, cron on Mac/Linux). See [`SETUP_GUIDE.md`](SETUP_GUIDE.md) for a detailed walkthrough.

---

## Configuration

Non-secret settings live in the `CONFIG` block near the top of `bot.py`:

| Setting | What it does |
|---|---|
| `send_time` | Time of day to send (24-hour, local clock) |
| `tweets_per_tier` | How many posts per account to send the AI, by priority tier |
| `apify_max_items` | Safety cap on tweets pulled per run (controls cost) |
| `max_research_articles` | How many news articles/headlines to include |
| `network_wait_seconds` | How long to wait for internet on startup before giving up |

---

## What I learned

This project taught me a lot the hard way:

- **Web scraping is fragile.** The original plan used Nitter to read X for free — but Nitter had basically died, so every account came back empty. Switching to a managed scraping service fixed it.
- **"Free" tiers have hidden gates.** The first scraping actor I tried secretly returned demo/placeholder data on the free plan. Reading the raw output is what revealed it.
- **Token limits are real.** Once the bot pulled hundreds of posts, the AI request got too big and had to be capped and trimmed.
- **OAuth tokens expire.** Gmail logins silently expired every week until I switched the Google app to production mode.
- **Diagnostics save you.** Adding logging that dumps *why* data was dropped turned hours of guessing into minutes of fixing.

---

## Notes & limitations

- This bot summarizes what **other people** post. It is **not financial advice** — always do your own research before making any investment decision.
- Some news sources are paywalled or block automated access, so coverage from those can be limited to headlines (or nothing).
- Scraping methods can break when sites change; occasional maintenance is expected.

---

## License

MIT — free to use, modify, and share.
