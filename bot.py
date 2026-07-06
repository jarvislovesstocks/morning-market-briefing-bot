"""
Morning Market Briefing Bot
============================
Reads the last 24 hours of posts from a list of X (Twitter) accounts plus a few
research sites, uses an LLM (Groq / Llama 3.3) to write a beginner-friendly
market summary, and emails it to you every morning.

Secrets (API keys, Gmail address) are loaded from a local .env file — see
.env.example. Nothing sensitive is stored in this file.
"""

import os
import json
import sqlite3
import time
import re
import base64
import logging
import schedule
import requests
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from bs4 import BeautifulSoup
from groq import Groq

# ── Google Gmail imports ──────────────────────────────────────────────────────
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# ─────────────────────────────────────────────────────────────────────────────
# SECRETS  —  loaded from a local .env file (never committed to git)
# ─────────────────────────────────────────────────────────────────────────────
# Copy .env.example to .env and fill in your own values. The load_dotenv() call
# reads that file so your keys stay OUT of the code and OUT of GitHub.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # python-dotenv not installed; fall back to real environment variables
    pass


def _require_env(name: str) -> str:
    """Fetch a required secret from the environment, with a friendly error."""
    val = os.environ.get(name, "").strip()
    if not val:
        raise SystemExit(
            f"\nMissing required setting: {name}\n"
            f"Create a .env file (copy .env.example) and add {name}=your_value\n"
        )
    return val


# ─────────────────────────────────────────────────────────────────────────────
# CONFIG  —  non-secret settings live here; secrets come from .env above
# ─────────────────────────────────────────────────────────────────────────────
CONFIG = {
    # Your Gmail address (the bot will send FROM and TO this address)
    "gmail_address": _require_env("GMAIL_ADDRESS"),

    # Groq API key (free at console.groq.com — no credit card needed)
    "groq_api_key": _require_env("GROQ_API_KEY"),

    # Apify API token (reads X/Twitter reliably — from console.apify.com/settings/integrations)
    "apify_api_token": _require_env("APIFY_API_TOKEN"),

    # Safety cap: max total tweets pulled per morning across ALL accounts.
    # Keeps you well inside Apify's free credits. 120 = ~15 per account.
    "apify_max_items": 120,

    # How many tweets to actually SEND to the AI per account, by priority tier.
    # Higher for trusted voices so we capture everything important they said;
    # lower for noisy accounts. Still stays within Groq's free-tier size limit.
    "tweets_per_tier": {
        "VERY IMPORTANT": 25,
        "IMPORTANT": 12,
        "GOOD": 4,
    },
    # Max research articles to send to the AI, and how much of each.
    "max_research_articles": 15,
    "research_chars_each": 450,
    # Max linked-article characters to attach per tweet (0 = don't send linked articles)
    "tweet_article_chars": 300,

    # Daily send time (24-hour, uses your ROG's local clock — you're in ET, so 07:00 = 7 AM your time)
    "send_time": "07:00",

    # How long to wait for internet after waking, before giving up (seconds)
    "network_wait_seconds": 120,

    # Where to store the database
    "db_path": "briefing_memory.db",

    # Path to Gmail OAuth credentials JSON (download from Google Cloud Console)
    "gmail_credentials_path": "gmail_credentials.json",
    "gmail_token_path": "gmail_token.json",
}

# ─────────────────────────────────────────────────────────────────────────────
# ACCOUNTS  —  the X/Twitter accounts to follow, and how much to weight each.
# Replace these examples with the accounts YOU want to track. Priority tiers
# control how much coverage each gets: VERY IMPORTANT leads the summary,
# IMPORTANT gets solid coverage, GOOD is secondary color.
# ─────────────────────────────────────────────────────────────────────────────
ACCOUNTS = [
    # (username,          priority_label,   short_description)
    ("example_lead",      "VERY IMPORTANT", "Lead voice — prioritize heavily"),
    ("example_analyst1",  "IMPORTANT",      "Strong signal — include thoroughly"),
    ("example_analyst2",  "IMPORTANT",      "Strong signal — include thoroughly"),
    ("example_extra1",    "GOOD",           "Useful context — include key points"),
    ("example_extra2",    "GOOD",           "Useful context — include key points"),
]

# Research websites to scrape (full-article attempt; many are paywalled = titles only)
RESEARCH_SITES = [
    {
        "name": "Digitimes",
        "url": "https://www.digitimes.com",
        "article_selector": "a",
        "article_pattern": r"/news/|/article/",
    },
    {
        "name": "TrendForce",
        "url": "https://www.trendforce.com",
        "article_selector": "a",
        "article_pattern": r"/press/|/news/|/research/",
    },
]

# RSS news feeds (titles + blurbs only — bypasses paywalls/device checks).
# WSJ has no AI-only feed; their Technology feed carries the AI coverage.
RSS_FEEDS = [
    {
        "name": "WSJ Technology",
        "url": "https://www.wsj.com/xml/rss/3_7455.xml",
    },
]

# Apify actor that reads X/Twitter (pay-per-result, works via API on free credits)
APIFY_ACTOR_ID = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

# Make stdout UTF-8 so emoji in log messages don't crash on Windows (cp1252)
try:
    sys_stdout = __import__("sys").stdout
    sys_stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[
        logging.FileHandler("briefing_bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


# ══════════════════════════════════════════════════════════════════════════════
# DATABASE  —  stores seen URLs and past summaries for memory
# ══════════════════════════════════════════════════════════════════════════════

def init_db(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_items (
            url TEXT PRIMARY KEY,
            source TEXT,
            seen_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            summary TEXT,
            bullish_tickers TEXT,
            created_at TEXT
        )
    """)
    conn.commit()
    return conn


def is_seen(conn, url: str) -> bool:
    row = conn.execute("SELECT 1 FROM seen_items WHERE url=?", (url,)).fetchone()
    return row is not None


def mark_seen(conn, url: str, source: str):
    conn.execute(
        "INSERT OR IGNORE INTO seen_items (url, source, seen_at) VALUES (?,?,?)",
        (url, source, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def save_summary(conn, summary: str, tickers: str):
    conn.execute(
        "INSERT INTO summaries (date, summary, bullish_tickers, created_at) VALUES (?,?,?,?)",
        (datetime.now(timezone.utc).date().isoformat(), summary, tickers, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def get_recent_summaries(conn, days: int = 7) -> list[dict]:
    rows = conn.execute(
        "SELECT date, summary, bullish_tickers FROM summaries ORDER BY id DESC LIMIT ?",
        (days,),
    ).fetchall()
    return [{"date": r[0], "summary": r[1], "tickers": r[2]} for r in rows]


def cleanup_old_seen(conn, days: int = 3):
    """Remove seen items older than N days to keep DB small."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn.execute("DELETE FROM seen_items WHERE seen_at < ?", (cutoff,))
    conn.commit()


# ══════════════════════════════════════════════════════════════════════════════
# SCRAPING  —  X accounts via Apify, articles via BeautifulSoup
# ══════════════════════════════════════════════════════════════════════════════

def _extract_field(item: dict, *names):
    """Grab the first present, non-empty field from a tweet item (schemas vary)."""
    for n in names:
        if n in item and item[n]:
            return item[n]
    return None


def _parse_apify_datetime(raw) -> datetime | None:
    """Parse the various date formats Apify actors return into a UTC datetime."""
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw, tz=timezone.utc)
        except Exception:
            return None
    s = str(raw).strip()
    # Twitter classic format: "Wed Oct 10 20:19:24 +0000 2018"
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def scrape_all_x_accounts(accounts: list, cutoff: datetime, conn) -> dict:
    """Pull recent tweets for ALL accounts in one Apify run, then group by author.
    Returns {username: {priority, description, tweets:[...]}}."""

    handles = [a[0] for a in accounts]
    log.info(f"Fetching X posts via Apify for {len(handles)} accounts...")

    url = (
        f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}"
        f"/run-sync-get-dataset-items?token={CONFIG['apify_api_token']}"
    )

    # This actor uses Twitter advanced-search queries. Build one "from:handle since:DATE"
    # query per account so we only get their own recent posts.
    since_str = cutoff.strftime("%Y-%m-%d_%H:%M:%S_UTC")
    search_terms = [f"from:{h} since:{since_str}" for h in handles]
    payload = {
        "searchTerms": search_terms,
        "maxItems": CONFIG.get("apify_max_items", 120),
        "sort": "Latest",
        "lang": "en",
    }

    # Prepare empty result buckets so every account is represented
    results = {
        a[0]: {"priority": a[1], "description": a[2], "tweets": []}
        for a in accounts
    }

    try:
        resp = requests.post(url, json=payload, timeout=300)
        if resp.status_code not in (200, 201):
            log.error(f"Apify returned HTTP {resp.status_code}: {resp.text[:300]}")
            return results
        items = resp.json()
    except Exception as e:
        log.error(f"Apify request failed: {e}")
        return results

    if not isinstance(items, list):
        log.error(f"Unexpected Apify response shape: {type(items)}")
        return results

    # Detect demo-mode / billing-gated response (placeholder rows like {"demo": true})
    if items and isinstance(items[0], dict) and set(items[0].keys()) <= {"demo"}:
        log.error(
            "⚠️  This actor returned DEMO data, not real tweets. That means Apify is "
            "running it in demo mode — the free plan likely needs a payment method "
            "enabled for API access. No real posts were retrieved."
        )
        return results

    log.info(f"Apify returned {len(items)} raw tweets. Filtering to last 24h...")

    # Map lowercase handle -> canonical username for matching
    handle_map = {a[0].lower(): a[0] for a in accounts}

    # Diagnostics
    authors_seen = []
    dropped_no_author = 0
    dropped_untracked = 0
    dropped_no_text = 0
    dropped_old_or_nodate = 0

    kept = 0
    for item in items:
        # Author handle can live under several keys depending on actor version
        author_obj = item.get("author") or item.get("user") or {}
        author = (
            _extract_field(item, "userName", "username", "screen_name", "authorUsername")
            or _extract_field(author_obj, "userName", "screen_name", "username", "handle")
        )
        if not author:
            dropped_no_author += 1
            continue
        # Some actors prefix with '@' — strip it
        author = str(author).lstrip("@")
        authors_seen.append(author)
        canonical = handle_map.get(author.lower())
        if not canonical:
            dropped_untracked += 1
            continue  # not one of our tracked accounts

        text = _extract_field(item, "text", "full_text", "fullText", "content")
        if not text:
            dropped_no_text += 1
            continue

        raw_dt = _extract_field(item, "createdAt", "created_at", "date", "timestamp")
        tweet_dt = _parse_apify_datetime(raw_dt)
        if tweet_dt is None or tweet_dt < cutoff:
            dropped_old_or_nodate += 1
            continue

        tweet_url = _extract_field(item, "url", "twitterUrl", "tweetUrl") or ""

        # Collect external links from the tweet (for reading linked articles)
        links = []
        entities = item.get("entities") or {}
        for u in (entities.get("urls") or []):
            expanded = u.get("expanded_url") or u.get("url")
            if expanded and "twitter.com" not in expanded and "x.com" not in expanded:
                links.append(expanded)
        # Fallback: regex any http link out of the text
        if not links:
            for m in re.findall(r"https?://[^\s]+", text):
                if "twitter.com" not in m and "x.com" not in m and "t.co" not in m:
                    links.append(m)

        results[canonical]["tweets"].append({
            "username": canonical,
            "text": text,
            "url": tweet_url,
            "datetime": tweet_dt.isoformat(),
            "links": links[:3],
        })
        kept += 1

    # If Apify gave us data but we kept nothing, dump diagnostics so we can see why
    if kept == 0 and len(items) > 0:
        log.warning("⚠️  Got raw tweets but kept 0. Diagnostic breakdown:")
        log.warning(f"     dropped (no author field): {dropped_no_author}")
        log.warning(f"     dropped (author not in tracked list): {dropped_untracked}")
        log.warning(f"     dropped (no text field): {dropped_no_text}")
        log.warning(f"     dropped (old or unparseable date): {dropped_old_or_nodate}")
        log.warning(f"     authors actually seen: {authors_seen[:15]}")
        log.warning(f"     keys on first raw item: {list(items[0].keys())}")
        try:
            with open("apify_debug.json", "w", encoding="utf-8") as f:
                json.dump(items[:3], f, indent=2, ensure_ascii=False, default=str)
            log.warning("     Wrote first 3 raw tweets to apify_debug.json for inspection.")
        except Exception as e:
            log.warning(f"     Could not write debug file: {e}")

    # Now fetch linked articles for each kept tweet
    for username, data in results.items():
        n = len(data["tweets"])
        if n:
            log.info(f"  @{username}: {n} new posts")
        for tweet in data["tweets"]:
            article_texts = []
            for link in tweet["links"]:
                if not is_seen(conn, link):
                    atext = fetch_article_text(link)
                    if atext:
                        article_texts.append({"url": link, "text": atext[:3000]})
                    mark_seen(conn, link, username)
                    time.sleep(0.5)
            tweet["articles"] = article_texts

    log.info(f"Total tweets kept (last 24h, tracked accounts): {kept}")
    return results


def fetch_article_text(url: str) -> str | None:
    """Fetch and extract readable text from an article URL (respects paywalls — skips locked content)."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")

        # Remove nav/footer/ads
        for tag in soup(["nav", "footer", "aside", "script", "style", "header", "form"]):
            tag.decompose()

        # Try common article selectors
        for sel in ["article", "main", ".article-body", ".post-content", ".entry-content", "#content"]:
            el = soup.select_one(sel)
            if el:
                text = el.get_text(separator=" ", strip=True)
                if len(text) > 200:
                    return text[:4000]

        # Fallback: all paragraph text
        paragraphs = soup.select("p")
        text = " ".join(p.get_text(strip=True) for p in paragraphs if len(p.get_text(strip=True)) > 40)
        return text[:4000] if len(text) > 200 else None

    except Exception as e:
        log.debug(f"Article fetch failed {url}: {e}")
        return None


def scrape_research_site(site: dict, cutoff: datetime, conn) -> list[dict]:
    """Scrape article headlines + content from a research website."""
    log.info(f"Scraping {site['name']}: {site['url']}")
    articles = []

    try:
        resp = requests.get(site["url"], headers=HEADERS, timeout=15)
        soup = BeautifulSoup(resp.text, "html.parser")

        links_found = set()
        for a in soup.select(site["article_selector"]):
            href = a.get("href", "")
            if not href:
                continue
            if not href.startswith("http"):
                href = site["url"].rstrip("/") + "/" + href.lstrip("/")
            if re.search(site["article_pattern"], href) and href not in links_found:
                links_found.add(href)

        log.info(f"  Found {len(links_found)} article links on {site['name']}")

        for url in list(links_found)[:15]:  # check up to 15 articles
            if is_seen(conn, url):
                continue
            text = fetch_article_text(url)
            if text:
                articles.append({
                    "source": site["name"],
                    "url": url,
                    "text": text[:3000],
                })
            mark_seen(conn, url, site["name"])
            time.sleep(0.8)

    except Exception as e:
        log.error(f"Error scraping {site['name']}: {e}")

    log.info(f"  {len(articles)} new articles from {site['name']}")
    return articles


def scrape_rss_feed(feed: dict, cutoff: datetime, conn) -> list[dict]:
    """Read an RSS feed for recent headlines + blurbs. Bypasses paywalls/device
    checks because RSS is machine-readable. Fails gracefully if the feed is blocked."""
    log.info(f"Reading RSS feed: {feed['name']} ({feed['url']})")
    articles = []
    try:
        resp = requests.get(feed["url"], headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            log.warning(f"  {feed['name']} returned HTTP {resp.status_code} — skipping (email still sends).")
            return articles
        # Parse as XML
        soup = BeautifulSoup(resp.content, "xml")
        items = soup.find_all("item")
        if not items:
            # Some feeds use Atom <entry> instead of RSS <item>
            items = soup.find_all("entry")
        log.info(f"  Found {len(items)} items in {feed['name']} feed")

        for it in items:
            title_el = it.find("title")
            title = title_el.get_text(strip=True) if title_el else ""
            if not title:
                continue

            desc_el = it.find("description") or it.find("summary") or it.find("content")
            desc = desc_el.get_text(strip=True) if desc_el else ""

            link_el = it.find("link")
            link = ""
            if link_el:
                link = link_el.get_text(strip=True) or link_el.get("href", "")

            # Date filtering (RSS pubDate or Atom updated/published)
            date_el = it.find("pubDate") or it.find("published") or it.find("updated")
            item_dt = _parse_apify_datetime(date_el.get_text(strip=True)) if date_el else None
            # RSS pubDate format: "Wed, 18 Jun 2026 14:30:00 GMT" — try that too
            if item_dt is None and date_el:
                try:
                    item_dt = datetime.strptime(
                        date_el.get_text(strip=True), "%a, %d %b %Y %H:%M:%S %Z"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    item_dt = None

            # If we can't determine the date, include it (better than dropping news)
            if item_dt is not None and item_dt < cutoff:
                continue

            # Skip if we've already reported this headline
            dedup_key = link or title
            if is_seen(conn, dedup_key):
                continue
            mark_seen(conn, dedup_key, feed["name"])

            articles.append({
                "source": feed["name"],
                "url": link,
                # Combine title + short blurb; this is the "titles only" content
                "text": f"{title}. {desc[:300]}".strip(),
                "title_only": True,
            })

        log.info(f"  {len(articles)} new headlines from {feed['name']}")
    except Exception as e:
        log.warning(f"  Could not read {feed['name']} feed: {e} — skipping (email still sends).")

    return articles


# ══════════════════════════════════════════════════════════════════════════════
# AI ANALYSIS  —  Groq (free) generates the briefing
# ══════════════════════════════════════════════════════════════════════════════

def build_prompt(tweets_by_account: dict, research_articles: list, past_summaries: list) -> str:
    """Construct the full prompt for Claude."""

    # Account priority context
    account_priority_text = "\n".join(
        f"  @{a[0]} — {a[1]}: {a[2]}" for a in ACCOUNTS
    )

    # Format past summaries for memory context
    memory_text = ""
    if past_summaries:
        memory_text = (
            "\n\n### BACKGROUND FROM PAST DAYS (READ-ONLY CONTEXT) ###\n"
            "These are summaries you wrote on previous days. They are ONLY here so you\n"
            "understand ongoing storylines. You MUST NOT use them as a source of today's\n"
            "information, and you MUST NOT attribute any opinion to an account based on them.\n"
            "If an account did not post today, you may not say anything about what they think.\n"
        )
        for s in past_summaries[:5]:
            memory_text += f"\n[{s['date']}]\n{s['summary']}\nBullish: {s['tickers']}\n"

    # Format tweets — cap per account by priority tier (keeps request small + focused)
    tier_caps = CONFIG.get("tweets_per_tier", {"VERY IMPORTANT": 15, "IMPORTANT": 8, "GOOD": 3})
    art_chars = CONFIG.get("tweet_article_chars", 300)
    tweets_text = ""
    total_sent = 0
    for username, data in tweets_by_account.items():
        priority = data["priority"]
        tweets = data["tweets"]
        if not tweets:
            continue
        cap = tier_caps.get(priority, 5)
        # Most recent first, then take the top `cap`
        sorted_tweets = sorted(tweets, key=lambda t: t.get("datetime", ""), reverse=True)[:cap]
        tweets_text += f"\n\n### @{username} ({priority}) — showing {len(sorted_tweets)} of {len(tweets)} posts\n"
        for t in sorted_tweets:
            tweets_text += f"- {t['text']}\n"
            if art_chars > 0:
                for art in t.get("articles", []):
                    tweets_text += f"  [LINKED ARTICLE]: {art['text'][:art_chars]}\n"
            total_sent += 1

    # Format research articles — cap count and length
    max_arts = CONFIG.get("max_research_articles", 10)
    art_each = CONFIG.get("research_chars_each", 500)
    research_text = ""
    for art in research_articles[:max_arts]:
        research_text += f"\n\n### {art['source']} Article:\n{art['text'][:art_each]}\n"

    prompt = f"""You are explaining the stock market to a smart 16-year-old named Audrey who is learning to invest. She follows expert investors on X but can't always understand their technical posts, and she doesn't have time to read them all. Your job is to read everything for her and explain — in simple, friendly language a teenager can follow — what the experts are actually saying and why it matters. You are her translator and tutor, NOT a Wall Street analyst.

=== ACCOUNT PRIORITY TIERS ===
{account_priority_text}

The "VERY IMPORTANT" account (@aleabitoreddit) should dominate the summary.
"IMPORTANT" accounts should each get solid coverage.
"GOOD" accounts add supporting color — secondary.

=== TODAY'S X POSTS ===
{tweets_text if tweets_text else "(No new posts found today)"}

=== RESEARCH HEADLINES & ARTICLES (Digitimes, TrendForce, WSJ Tech) ===
{research_text if research_text else "(No new articles found today)"}

{memory_text}

=== STEP 1: DECIDE WHAT MATTERS (do this silently before writing) ===
Read EVERY post above. For each one, decide if it is MARKET-RELEVANT news/analysis or just noise.

INCLUDE posts about: a stock price moving, a company announcement or partnership, earnings, a product or technology development, an analyst/expert opinion on a specific company, an industry trend, a deal, or a specific investing idea with a reason.

SKIP entirely (do not mention at all): the user asking their followers a question, thanking or praising a community/country/fans, personal chit-chat, jokes with no market point, retweets with no added comment, and anything not about markets, companies, or technology.

RANK what's left by importance. A concrete event (a stock moved 8%, a partnership was announced, a system is shipping) is ALWAYS more important than a vague musing or an open question. Lead with the most concrete, specific, market-moving items. Do not let a throwaway "anyone have ideas?" post crowd out real news.

=== STEP 2: THE ANTI-MAKING-THINGS-UP RULE (CRITICAL) ===
You may ONLY state facts that literally appear in the post or article text above. This is the most important rule in the entire job.
- NEVER add a number (price, market cap, asset value, percentage) that is not written in the post itself. If the post doesn't give a number, don't give one.
- NEVER add a reason, opinion, or detail the author didn't actually write.
- If a post just names a ticker without explaining why, say exactly that: "@user mentioned $XYZ but didn't give details."
- If you're not sure what a post means, say it plainly rather than guessing: "@user posted about $XYZ — the post is brief and hard to interpret."
- Do not soften or change the author's meaning. If they ASKED a question, say they asked; don't reframe it as them recommending something.
A made-up number or invented reason is the worst possible error — Audrey might risk real money on it.

=== STEP 3: EXPLAIN LIKE SHE'S 16 ===
If you use a technical term WITHOUT explaining it, you've failed. Every technical or industry term gets an immediate plain-English explanation in parentheses, every time.
Terms that always need explaining include (not limited to): VCSEL, InP/indium phosphide, GaAs, GaN, microLED, CPO/co-packaged optics, CW laser, silicon photonics, edge-emitting laser, foundry, hyperscaler, CoWoS, HBM, wafer, packaging, substrate, node, NAV discount, market cap, MBE, quantum dot.

WRONG: "@photoncap discussed InP edge-emitting lasers and GaAs VCSELs."
RIGHT: "@photoncap talked about two kinds of tiny lasers: InP edge-emitting lasers (made from a material called indium phosphide, good for sending data long distances) and GaAs VCSELs (a cheaper, smaller laser for short distances)."

If a post is in another language, translate it and use it if it's market-relevant; if you can't translate it confidently, skip it.

=== YOUR TASK: WRITE THE EMAIL IN THIS EXACT STRUCTURE ===

**PARAGRAPH 1 — What the experts are saying (the main summary)**
Cover the market-relevant posts you selected in Step 1, most important first, weighted by account priority (lead with @aleabitoreddit). Be CONCISE but COMPLETE: include every important item, but say each in as few clear words as possible. Concrete and specific beats long and vague. A good item reads like: "@aleabitoreddit noted Trump announced an Intel + Apple partnership, which sent Intel's stock ($INTC) up 8% in one day." Explain jargon as you go (Step 3). Do not pad. If nothing market-relevant was posted, say so in one sentence and move on.

HONESTY: Only describe posts that actually appear above. If an account didn't post, don't mention it or guess what it thinks. Follow Step 2 strictly.

**PARAGRAPH 2 — News headlines (2-4 sentences)**
Briefly cover the most relevant headlines from the research sources (Digitimes, TrendForce, WSJ Tech). These are mostly just headlines/titles, so report them AS headlines — do not invent article details you can't see. Explain any jargon. If no relevant headlines, say so in one sentence.

**BULLISH TICKERS (split by source)**
Two lines of stock tickers. "Bullish" = a source said positive things about a company, expects it to do well, or is buying/holding.

Bullish from X: $TICK1, $TICK2 ...
Bullish from News: $TICK3, $TICK4 ...

Rules:
- A ticker goes on "from X" ONLY if today's X posts were positive about it; on "from News" ONLY if a headline/article today was positive about it.
- You may include a clearly-praised company even if the ticker symbol wasn't printed (e.g. positive about TSMC → $TSM). If you include a company only because it benefits from a positive THEME rather than being directly praised, tag it "(theme)", like "$MU (theme)".
- Do NOT include a ticker just because it was mentioned — it must be POSITIVE sentiment. A ticker from a question ("anyone have ideas on $ACMR?") is NOT bullish.
- Order most-confident first. Never carry tickers over from past days.
- If a line has nothing: Bullish from X: (none today)
- After the two lines, add ONE sentence: "Bullish just means these sources expect those companies to do well — it's not a guarantee or advice to buy."
"""
    return prompt


def generate_briefing(tweets_by_account: dict, research_articles: list, past_summaries: list) -> tuple[str, str]:
    """Call Groq (free) to generate the briefing. Returns (full_text, tickers_line)."""
    client = Groq(api_key=CONFIG["groq_api_key"])

    prompt = build_prompt(tweets_by_account, research_articles, past_summaries)

    # Safety net: Groq free tier allows ~12,000 tokens/min (input+output).
    # We reserve ~1500 for output, so keep input under ~9,500 tokens (~38,000 chars).
    # If the prompt is still too big, trim from the middle (keeps instructions + ending).
    MAX_INPUT_CHARS = 34000
    if len(prompt) > MAX_INPUT_CHARS:
        log.warning(
            f"Prompt is {len(prompt)} chars — trimming to ~{MAX_INPUT_CHARS} "
            f"to fit Groq's free-tier limit."
        )
        head = prompt[: int(MAX_INPUT_CHARS * 0.7)]
        tail = prompt[-int(MAX_INPUT_CHARS * 0.3):]
        prompt = head + "\n\n[...some content trimmed to fit size limit...]\n\n" + tail

    log.info("Calling Groq (llama-3.3-70b) to generate briefing...")
    response = client.chat.completions.create(
        model="llama-3.3-70b-versatile",   # Groq's best free model — very capable
        max_tokens=1500,
        messages=[{"role": "user", "content": prompt}],
    )

    full_text = response.choices[0].message.content

    # Extract both bullish lines (from X / from News) for memory storage
    bullish_lines = []
    for line in full_text.splitlines():
        s = line.strip()
        if s.startswith("Bullish from X:") or s.startswith("Bullish from News:") or s.startswith("Bullish:"):
            bullish_lines.append(s)
    tickers_line = " | ".join(bullish_lines)

    return full_text, tickers_line


# ══════════════════════════════════════════════════════════════════════════════
# EMAIL  —  Format as HTML and send via Gmail API
# ══════════════════════════════════════════════════════════════════════════════

def briefing_to_html(briefing_text: str, today: str) -> str:
    """Convert plain-text briefing to a clean HTML email."""
    paragraphs = []
    current = []
    bullish_x = ""
    bullish_news = ""
    bullish_explainer = ""

    for line in briefing_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Bullish from X:"):
            bullish_x = stripped.replace("Bullish from X:", "").strip()
        elif stripped.startswith("Bullish from News:"):
            bullish_news = stripped.replace("Bullish from News:", "").strip()
        elif stripped.startswith("Bullish:"):  # backward-compat single line
            bullish_x = stripped.replace("Bullish:", "").strip()
        elif stripped.lower().startswith("bullish just means") or (
            "bullish" in stripped.lower() and "means" in stripped.lower() and len(stripped) > 40
        ):
            bullish_explainer = stripped
        elif stripped.startswith("**PARAGRAPH") or stripped.startswith("PARAGRAPH"):
            if current:
                paragraphs.append(" ".join(current).strip())
                current = []
        elif stripped.startswith("**BULLISH") or stripped.upper().startswith("BULLISH TICKERS"):
            if current:
                paragraphs.append(" ".join(current).strip())
                current = []
        elif stripped:
            current.append(stripped)

    if current:
        paragraphs.append(" ".join(current).strip())

    def _badges(raw: str) -> str:
        none_markers = ("(none today)", "(none mentioned today)", "(none)", "none today")
        if not raw or raw.lower() in none_markers:
            return '<span style="color:#888;font-size:13px;">— none today —</span>'
        # Split on commas first; if that yields one blob, split on whitespace.
        # Also handle "(theme)" tags staying attached to their ticker.
        if "," in raw:
            tickers = [t.strip() for t in raw.split(",") if t.strip()]
        else:
            # Insert a break before each $ so "$A$B$C" becomes separate tickers,
            # then split on whitespace.
            spaced = re.sub(r"(?<!^)\$", " $", raw)
            tickers = [t.strip() for t in spaced.split() if t.strip()]
            # Re-attach a trailing "(theme)" to the previous ticker if it split off
            merged = []
            for tok in tickers:
                if tok.lower().startswith("(theme") and merged:
                    merged[-1] = merged[-1] + " (theme)"
                else:
                    merged.append(tok)
            tickers = merged
        if not tickers:
            return '<span style="color:#888;font-size:13px;">— none today —</span>'
        return "".join(
            f'<span style="display:inline-block;background:#1a472a;color:#7fff7f;'
            f'font-weight:700;padding:4px 12px;border-radius:20px;margin:4px;'
            f'font-size:15px;letter-spacing:1px;">{t}</span>'
            for t in tickers
        )

    # Build the bullish section with two labeled rows
    tickers_html = f"""
    <div style="background:#0d2b1a;border:1px solid #2d6a3f;border-radius:10px;padding:18px 22px;margin-top:22px;">
      <div style="color:#4ade80;font-weight:700;font-size:13px;letter-spacing:2px;margin-bottom:14px;">📈 BULLISH WATCH LIST</div>

      <div style="margin-bottom:14px;">
        <div style="color:#93c5fd;font-size:11px;font-weight:700;letter-spacing:1px;margin-bottom:6px;">FROM YOUR X ACCOUNTS</div>
        <div>{_badges(bullish_x)}</div>
      </div>

      <div>
        <div style="color:#fbbf24;font-size:11px;font-weight:700;letter-spacing:1px;margin-bottom:6px;">FROM RESEARCH SITES</div>
        <div>{_badges(bullish_news)}</div>
      </div>
    </div>"""

    if bullish_explainer:
        tickers_html += (
            f'<div style="color:#94a3b8;font-size:12px;line-height:1.6;margin-top:10px;'
            f'font-style:italic;">{bullish_explainer}</div>'
        )

    # Build paragraphs HTML
    paras_html = ""
    para_labels = ["📊 Market Summary", "🌐 Research Site News"]
    for i, p in enumerate(paragraphs[:2]):
        label = para_labels[i] if i < len(para_labels) else f"Section {i+1}"
        paras_html += f"""
        <div style="margin-bottom:24px;">
          <div style="color:#60a5fa;font-size:12px;font-weight:700;letter-spacing:2px;
                      text-transform:uppercase;margin-bottom:8px;">{label}</div>
          <p style="color:#e2e8f0;line-height:1.75;font-size:15px;margin:0;">{p}</p>
        </div>"""

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#0f172a;font-family:'Segoe UI',Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#0f172a;padding:30px 0;">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;">

        <!-- Header -->
        <tr><td style="background:linear-gradient(135deg,#1e3a5f,#0f2744);
                       border-radius:12px 12px 0 0;padding:28px 32px;">
          <div style="color:#60a5fa;font-size:11px;font-weight:700;letter-spacing:3px;
                      text-transform:uppercase;">Morning Briefing</div>
          <div style="color:#f8fafc;font-size:24px;font-weight:700;margin:6px 0;">
            📰 Your Daily Market Intel
          </div>
          <div style="color:#94a3b8;font-size:13px;">{today}</div>
        </td></tr>

        <!-- Body -->
        <tr><td style="background:#1e293b;padding:28px 32px;border-radius:0 0 12px 12px;">
          {paras_html}
          {tickers_html}

          <!-- Footer -->
          <div style="margin-top:30px;padding-top:20px;border-top:1px solid #334155;
                      color:#64748b;font-size:11px;text-align:center;line-height:1.6;">
            This briefing is for informational purposes only and is not financial advice.<br>
            Always do your own research before making any investment decisions.
          </div>
        </td></tr>

      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return html


def get_gmail_service():
    """Authenticate and return Gmail API service."""
    creds = None
    token_path = CONFIG["gmail_token_path"]
    creds_path = CONFIG["gmail_credentials_path"]

    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, GMAIL_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def send_email(subject: str, html_body: str):
    """Send the briefing email via Gmail API."""
    log.info(f"Sending email to {CONFIG['gmail_address']}...")
    service = get_gmail_service()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = CONFIG["gmail_address"]
    msg["To"] = CONFIG["gmail_address"]
    msg.attach(MIMEText(html_body, "html"))

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    service.users().messages().send(userId="me", body={"raw": raw}).execute()
    log.info("✅ Email sent successfully!")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN PIPELINE
# ══════════════════════════════════════════════════════════════════════════════

def wait_for_network(max_wait: int = 120) -> bool:
    """Wait for internet to be reachable. Useful on a handheld that may
    still be connecting to WiFi right after waking. Returns True if online."""
    log.info("Checking for internet connection...")
    test_urls = ["https://www.google.com", "https://api.groq.com"]
    waited = 0
    while waited < max_wait:
        for url in test_urls:
            try:
                requests.get(url, timeout=5)
                log.info("✅ Internet is up.")
                return True
            except Exception:
                pass
        log.info(f"  No connection yet — waiting... ({waited}s/{max_wait}s)")
        time.sleep(10)
        waited += 10
    log.warning("⚠️  Network not available after waiting. Skipping this run.")
    return False


def run_briefing():
    """Full pipeline: scrape → analyze → email → save memory."""
    log.info("=" * 60)
    log.info("🚀 Starting Morning Briefing Pipeline")
    log.info("=" * 60)

    # Wait for WiFi (handheld may still be connecting after wake)
    if not wait_for_network(CONFIG.get("network_wait_seconds", 120)):
        return

    conn = init_db(CONFIG["db_path"])
    cleanup_old_seen(conn)

    # Cutoff: last 24 hours (UTC)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    today_str = datetime.now().strftime("%A, %B %d, %Y")

    # ── 1. Scrape X accounts (one Apify run for all of them) ─────────────────
    tweets_by_account = scrape_all_x_accounts(ACCOUNTS, cutoff, conn)

    # ── 2. Scrape research sites + read RSS news feeds ───────────────────────
    research_articles = []
    for site in RESEARCH_SITES:
        articles = scrape_research_site(site, cutoff, conn)
        research_articles.extend(articles)
        time.sleep(2)
    for feed in RSS_FEEDS:
        headlines = scrape_rss_feed(feed, cutoff, conn)
        research_articles.extend(headlines)
        time.sleep(1)

    # ── 3. Load memory ───────────────────────────────────────────────────────
    past_summaries = get_recent_summaries(conn, days=7)

    # ── 4. Check if we have any content ──────────────────────────────────────
    total_tweets = sum(len(d["tweets"]) for d in tweets_by_account.values())
    total_articles = len(research_articles)
    log.info(f"📊 Total content: {total_tweets} tweets, {total_articles} research articles")

    if total_tweets == 0 and total_articles == 0:
        log.warning("No new content found today. Sending notification email.")
        send_email(
            f"📰 Morning Briefing — {today_str} (No New Content)",
            f"<p style='font-family:Arial;color:#333;'>No new posts or articles were found in the last 24 hours. Will check again tomorrow.</p>",
        )
        return

    # ── 5. Generate AI briefing ───────────────────────────────────────────────
    briefing_text, tickers_line = generate_briefing(tweets_by_account, research_articles, past_summaries)

    # ── 6. Save to memory ─────────────────────────────────────────────────────
    save_summary(conn, briefing_text, tickers_line)

    # ── 7. Send email ─────────────────────────────────────────────────────────
    html = briefing_to_html(briefing_text, today_str)
    send_email(f"📰 Morning Market Briefing — {today_str}", html)

    conn.close()
    log.info("✅ Pipeline complete!")


# ══════════════════════════════════════════════════════════════════════════════
# SCHEDULER
# ══════════════════════════════════════════════════════════════════════════════

def safe_run():
    """Wrapper so one bad morning never crashes the whole bot."""
    try:
        run_briefing()
    except Exception as e:
        log.error(f"❌ Briefing run failed: {e}", exc_info=True)


if __name__ == "__main__":
    import sys

    if "--now" in sys.argv:
        # Run immediately for testing
        log.info("Running in immediate test mode...")
        safe_run()
    else:
        # Schedule daily at 7:00 AM (ROG's local clock)
        log.info(f"⏰ Briefing bot scheduled for {CONFIG['send_time']} daily.")
        log.info("   Run with --now to test immediately.")
        schedule.every().day.at(CONFIG["send_time"]).do(safe_run)
        while True:
            schedule.run_pending()
            time.sleep(30)