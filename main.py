"""
Daily Editorial Pipeline — BCS Mentor
=====================================
Runs on GitHub Actions every morning (cron 05:00 Bangladesh time; GitHub often
starts it hours late).

Flow:
  1. Pull the day's pieces from opinion-section feeds and path-scoped Google
     News queries (sources.py). The SOURCE is the gate: every feed is opinion
     by construction, and section index pages are dropped by URL shape.
  2. Dedupe against Firestore, extract the full text (trafilatura), and save
     each article — title, paper, author, type, category (keyword rules), an
     excerpt and the full text for in-app reading. NO model call per article.
  3. Once the day's articles are in, build the DAILY ANALYSIS — the one place
     Gemini is used, three requests for the whole day:
       a. analysis: today's notable pieces, the major issues and where the
          papers stand on them, the concepts being argued about, and English
          vocabulary with Bengali meanings — every claim tied to article
          numbers, which code checks against the articles actually sent
       b. 3-4 BCS-written-style questions with model answers, in Bengali
       c. the same questions and answers in English
     stored as `editorial_digests/{date}` (premium in the app).

Why no per-article model calls (changed 2026-11-30): they were ~25 requests a
day, each sending up to 30k characters and asking for a long summary, and the
runs kept hitting the job's 20-minute limit — 13 of the 20 runs to 2026-11-30
were cancelled, and November had editorials on only 10 days. Collection and
extraction alone take ~2 minutes; the analysis adds three calls.

Environment variables:
  GEMINI_API_KEY               may hold several comma-separated keys
  GEMINI_API_KEY_FALLBACK      tried when the keys above are blocked
  FIREBASE_SERVICE_ACCOUNT     required (raw JSON of the service-account key)
  FIREBASE_SERVICE_ACCOUNT_FILE  alternative: path to the key file (local dev)
  GEMINI_MODEL                 optional override (default: newest Flash)
  MAX_PER_SOURCE               default 3
  MAX_TOTAL                    default 40   (articles saved per run)
  MAX_GEMINI_CALLS             default 8    (real requests; the analysis needs 3)
  DIGEST_MIN_ARTICLES          default 4    (fewer → no analysis that day)

On Gemini quota, learned the hard way in September 2026: the editorial key once
billed against PREPAID CREDITS that drained to zero, and its 429s ("Your
prepayment credits are depleted") carry no "PerDay" marker — read as "slow
down", they were slept off for ~40 minutes a run for 16 days. common.py's
GeminiSession budgets back-off and stops on QuotaBlocked instead.
"""

import hashlib
import json
import os
import re
import sys
import time
from datetime import date as _date
from urllib.parse import quote, urljoin, urlparse

import requests

from firebase_admin import firestore, messaging

from sources import FEEDS, TOPIC_KEYWORDS, GNEWS_OPINION_TERMS, OFF_TOPIC_KEYWORDS, OFF_TOPIC_AUTHORS

# Fetching, extraction, encoding hygiene and Gemini plumbing are shared with
# the current-affairs pipeline (updates.py) — see common.py.
from common import (
    log, UA_HEADERS, today_bst, init_firebase, fetch_feed, resolve_gnews_link,
    extract_article, plain_text, looks_mojibake, detect_language,
    entry_age_hours, gemini_keys, GeminiSession,
)

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "")
# Per source and run: MAX_PER_SOURCE pieces SAVED, out of up to MAX_CANDIDATES
# links looked at. Until 2026-12-05 the cap was 3 and applied to the first links
# a feed listed, before dedupe — so a later run took the same 3 again, found them
# saved, and never reached the paper's other pieces (Prothom Alo prints ~9 a
# day, Daily Star and Dhaka Tribune 10-15).
MAX_PER_SOURCE = int(os.environ.get("MAX_PER_SOURCE", "12"))
MAX_CANDIDATES = int(os.environ.get("MAX_CANDIDATES", "25"))
MAX_TOTAL = int(os.environ.get("MAX_TOTAL", "90"))
OLDEST_DAYS = 2                 # a section page's piece older than this is not "today's"
MAX_GEMINI_CALLS = int(os.environ.get("MAX_GEMINI_CALLS", "8"))
DIGEST_MIN_ARTICLES = int(os.environ.get("DIGEST_MIN_ARTICLES", "4"))
RECENCY_HOURS = 36
MIN_ARTICLE_CHARS = 600
GEMINI_COOLDOWN_SECONDS = 6

DIGEST_MAX_ARTICLES = 40        # articles sent to the analysis call (two runs bring 40-60 a day)
DIGEST_REBUILD_NEW = 2          # new articles since the analysis that trigger a rebuild
DIGEST_ARTICLE_CHARS = 3500     # per article — an opinion piece argues its case up front
DIGEST_RETENTION_DAYS = 365

TODAY = today_bst()  # Bangladesh Standard Time — the app's notion of "today"

# Full article text stored on each doc for in-app reading. Firestore caps a
# document at 1 MiB; 45k chars is ~135 KB even in 3-byte Bengali UTF-8.
MAX_FULLTEXT_CHARS = 45000
EXCERPT_CHARS = 220


# ----------------------------------------------------------------------------
# Collection
# ----------------------------------------------------------------------------
def gnews_url(feed):
    """Google News RSS query for a feed. `domain` may include a URL path
    (site:samakal.com/opinion — verified working); `query` overrides the
    site: part entirely (multi-section sources); `terms` narrows further
    (None → language default, "" → no narrowing)."""
    lang = feed["lang"]
    hl, gl, ceid = ("bn", "BD", "BD:bn") if lang == "bn" else ("en-US", "US", "US:en")
    if feed.get("query"):
        q = f'{feed["query"]} when:1d'
    else:
        terms = feed.get("terms")
        if terms is None:
            terms = GNEWS_OPINION_TERMS[lang]
        q = f'site:{feed["domain"]} when:1d {terms}'.strip()
    return f"https://news.google.com/rss/search?q={quote(q)}&hl={hl}&gl={gl}&ceid={ceid}"


def fetch_html_links(feed):
    """Scrape article links off a section page — last resort for sites with
    no RSS that Google News doesn't index (e.g. New Age)."""
    resp = requests.get(feed["page"], headers=UA_HEADERS, timeout=25)
    resp.raise_for_status()
    seen, links = set(), []
    for link in re.findall(feed["link_pattern"], resp.text):
        link = urljoin(resp.url, link)  # patterns may match relative or //host links
        if link not in seen:
            seen.add(link)
            links.append(link)
    return links


def fetch_quintype(feed):
    """[(url, title)] from a Quintype site's search API (Prothom Alo) — the
    sections' stories of the last RECENCY_HOURS, newest first. The API ignores
    its `sort` parameter, so the order is ours."""
    since = int((time.time() - RECENCY_HOURS * 3600) * 1000)
    resp = requests.get(
        f'{feed["base"]}/api/v1/advanced-search',
        params={"section-id": ",".join(map(str, feed["section_ids"])),
                "published-after": since, "limit": 100,
                "fields": "headline,url,published-at,author-name,metadata"},
        headers=UA_HEADERS, timeout=25)
    resp.raise_for_status()
    stories = sorted(resp.json().get("items") or [],
                     key=lambda s: s.get("published-at") or 0, reverse=True)
    return [(s["url"], plain_text(s.get("headline") or ""), _quintype_author(s))
            for s in stories if s.get("url")]


def _quintype_author(story):
    """Prothom Alo files many columns under a generic author named "লেখা:"
    (trafilatura reads that label as the byline too) and puts the writer's
    name in metadata.author-location."""
    name = (story.get("author-name") or "").strip()
    if not name or name.rstrip(":").strip() == "লেখা":
        name = ((story.get("metadata") or {}).get("author-location") or "").strip()
    return name


def is_recent(entry):
    """Many opinion feeds omit dates, and some send unusable ones (see
    entry_age_hours) — in both cases accept the item and rely on dedupe."""
    age = entry_age_hours(entry)
    return age is None or age <= RECENCY_HOURS


# A path-scoped Google News query also returns the SECTION pages themselves
# (dhakatribune.com/opinion/editorial, dailyamardesh.com/op-ed) — they extract
# to a list of headlines, not an article. Their last path segment is one of
# these words, or the path is too short to name an article.
_SECTION_WORDS = {"opinion", "opinions", "editorial", "editorials", "op-ed", "oped",
                  "sub-editorial", "column", "columns", "views", "analysis",
                  "thoughts", "article", "articles", "categories", "post"}


def looks_like_article(url):
    parts = [p for p in urlparse(url).path.split("/") if p]
    # The Conversation keeps articles at the root: /<slug>-297473.
    if len(parts) == 1 and re.search(r"-\d{5,}$", parts[0]):
        return True
    if len(parts) < 2:
        return False
    last = parts[-1].lower()
    return last not in _SECTION_WORDS and len(last) >= 5


def article_type(url, kind):
    """editorial | op-ed | column | analysis — from the URL when it says, else
    the feed's own kind."""
    path = urlparse(url).path.lower()
    # Jugantor: /tp-ub-editorial/ (উপ-সম্পাদকীয়) and /tp-editorial/
    if "sub-editorial" in path or "/op-ed" in path or "/tp-ub-editorial" in path:
        return "op-ed"
    if "/editorial" in path or "/tp-editorial" in path:
        return "editorial"
    if "/column" in path:
        return "column"
    if "/analysis" in path or "/panorama" in path:
        return "analysis"
    return kind or "op-ed"


def _keyword_pattern(kw):
    """Word-boundary regex for a keyword. Plain substring matching misfired
    badly ("art" in "part", "culture" in "agriculture", "war" in "warning").
    English keywords get both boundaries plus an optional plural; Bengali
    keywords get a leading boundary only, so inflected forms still match
    (সংস্কৃতির, ভূ-রাজনীতিতে)."""
    esc = re.escape(kw.lower())
    if kw.isascii():
        return re.compile(r"\b" + esc + r"(?:e?s)?\b")
    # Not \b: Python counts Bengali vowel signs (া ি …) as non-word characters,
    # so \bধান matched inside সমাধান and every solution read as Agriculture
    # (found 2026-12-05). A keyword starts where no Bengali letter precedes it.
    return re.compile(r"(?<![ঀ-৿\w])" + esc)


_CATEGORY_PATTERNS = {
    category: [_keyword_pattern(kw) for kw in keywords]
    for category, keywords in TOPIC_KEYWORDS.items()
}


def match_category(text):
    """Return (category, score) for the best keyword match, or (None, 0)."""
    lowered = text.lower()
    best, best_score = None, 0
    for category, patterns in _CATEGORY_PATTERNS.items():
        score = sum(1 for p in patterns if p.search(lowered))
        if score > best_score:
            best, best_score = category, score
    return best, best_score


_OFF_TOPIC_PATTERNS = [_keyword_pattern(kw) for kw in OFF_TOPIC_KEYWORDS]


def off_topic(title, author, text):
    """Religion and lifestyle pieces — the app does not carry them (user's
    rule, 2026-12-05: BCS-relevant analysis only). By author for the religious
    columnists, else by how strongly the title and opening are about faith or
    lifestyle against how much they are about the exam's topics."""
    if author and any(a in author for a in OFF_TOPIC_AUTHORS):
        return True
    t = title.lower()
    head = f"{t}\n{text[:1500].lower()}"
    hits = sum(1 for p in _OFF_TOPIC_PATTERNS if p.search(head)) \
        + 2 * sum(1 for p in _OFF_TOPIC_PATTERNS if p.search(t))
    _cat, topic = match_category(head)
    return hits >= 3 and topic < 3


def too_old(page_date):
    """True when a page's own publication date (YYYY-MM-DD) is older than
    OLDEST_DAYS — section pages keep last week's pieces next to today's."""
    try:
        return (_date.fromisoformat(TODAY) - _date.fromisoformat(page_date[:10])).days > OLDEST_DAYS
    except (TypeError, ValueError):
        return False


def collect_candidates():
    """[{url, title, source, lang, origin, category, kind}] across all feeds."""
    candidates = []
    for feed in FEEDS:
        base = {"source": feed["name"], "lang": feed["lang"], "origin": feed["origin"],
                "kind": feed.get("kind", "op-ed"), "link_only": bool(feed.get("link_only")),
                "no_date_check": bool(feed.get("no_date_check"))}
        limit = feed.get("max_items", MAX_CANDIDATES)
        if feed["type"] == "html":
            try:
                links = fetch_html_links(feed)
            except Exception as exc:
                log.warning("Feed failed [%s]: %s", feed["name"], exc)
                continue
            for link in links[:limit]:
                candidates.append({**base, "url": link, "title": "",
                                   "category": feed["default_category"]})
            log.info("Feed [%s]: kept %d item(s)", feed["name"], min(len(links), limit))
            continue
        if feed["type"] == "quintype":
            try:
                stories = fetch_quintype(feed)
            except Exception as exc:
                log.warning("Feed failed [%s]: %s", feed["name"], exc)
                continue
            # Its own cap: the API lists only this paper's opinion sections, and
            # already-saved stories are skipped later by dedupe.
            stories = stories[:limit]
            for link, title, author in stories:
                category, _score = match_category(title)
                candidates.append({**base, "url": link, "title": title, "author": author,
                                   "category": category or feed["default_category"]})
            log.info("Feed [%s]: kept %d item(s)", feed["name"], len(stories))
            continue

        url = feed["url"] if feed["type"] == "rss" else gnews_url(feed)
        try:
            parsed = fetch_feed(url)
        except Exception as exc:
            log.warning("Feed failed [%s]: %s", feed["name"], exc)
            continue
        taken = 0
        for entry in parsed.entries:
            if taken >= limit:
                break
            if not is_recent(entry):
                continue
            title = plain_text(entry.get("title", ""))
            link = entry.get("link", "")
            if not link or not title:
                continue
            # e.g. Al Jazeera: only /opinions/ URLs are opinion pieces.
            if feed.get("path_filter") and feed["path_filter"] not in link:
                continue
            if feed["type"] == "gnews":
                # Google News titles end in " - <Publisher>".
                title = re.sub(r"\s+-\s+[^-]{2,60}$", "", title)
                link = resolve_gnews_link(link)
                if not link:
                    continue
            if not looks_like_article(link):
                log.info("Section page, not an article: %s", link[:90])
                continue
            category, _score = match_category(f"{title} {plain_text(entry.get('summary', ''))}")
            candidates.append({**base, "url": link, "title": title,
                               "category": category or feed["default_category"]})
            taken += 1
        log.info("Feed [%s]: kept %d item(s)", feed["name"], taken)
    return candidates


def excerpt_of(text):
    """The opening of the article, cut at a word, for cards and the showcase."""
    flat = " ".join(text.split())
    if len(flat) <= EXCERPT_CHARS:
        return flat
    cut = flat[:EXCERPT_CHARS].rsplit(" ", 1)[0]
    return cut + "…"


# ----------------------------------------------------------------------------
# Retention
# ----------------------------------------------------------------------------
def _where(col, field, op, value):
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return col.where(filter=FieldFilter(field, op, value))
    except ImportError:
        return col.where(field, op, value)


def _delete_all(db, snaps):
    batch, n = db.batch(), 0
    for n, snap in enumerate(snaps, 1):
        batch.delete(snap.reference)
        if n % 400 == 0:            # Firestore batch limit is 500 ops
            batch.commit()
            batch = db.batch()
    batch.commit()
    return n


def purge_old(db, col):
    """Articles keep the current calendar month (the app's archive shows this
    month); the daily analyses are small and keep a year, so a student can
    revise the year's debates before the written exam."""
    month_start = f"{TODAY[:7]}-01"
    n = _delete_all(db, list(_where(col, "date", "<", month_start).stream()))
    if n:
        log.info("Purged %d article(s) from previous months", n)
    days_ref = db.collection("editorial_meta").document("days")
    snap = days_ref.get()
    if snap.exists:
        dates = (snap.to_dict() or {}).get("dates", [])
        kept = sorted(d for d in dates if d >= month_start)
        if kept != sorted(dates):
            days_ref.set({"dates": kept})

    import datetime as dt
    cutoff = (dt.date.fromisoformat(TODAY) - dt.timedelta(days=DIGEST_RETENTION_DAYS)).isoformat()
    n = _delete_all(db, list(_where(db.collection("editorial_digests"), "date", "<", cutoff).stream()))
    if n:
        log.info("Purged %d daily analysis document(s) older than a year", n)


# ----------------------------------------------------------------------------
# Dashboard showcase
# ----------------------------------------------------------------------------
# The dashboard's slider is a shop window, not a reader: a headline, two lines,
# and a way through to the real reading view — ONE small document the dashboard
# fetches in a single read, no article bodies anywhere near it.
SHOWCASE_NATIONAL = ["Prothom Alo", "The Daily Star"]   # in display order
SHOWCASE_NATIONAL_MAX = 2
SHOWCASE_INTERNATIONAL_MAX = 2
SHOWCASE_MAX = 4


def pick_showcase(items):
    """The two flagship national papers, then other national papers, then one
    or two international pieces — never two from the same paper (the strip
    once showed The Daily Star and Project Syndicate twice each)."""
    chosen, papers = [], set()

    def take(item):
        if item["source"] in papers or len(chosen) >= SHOWCASE_MAX:
            return False
        papers.add(item["source"])
        chosen.append(item)
        return True

    national = [i for i in items if i["origin"] == "national"]
    for name in SHOWCASE_NATIONAL:
        for item in national:
            if item["source"] == name and take(item):
                break
    for item in national:
        if sum(c["origin"] == "national" for c in chosen) >= SHOWCASE_NATIONAL_MAX:
            break
        take(item)
    intl = 0
    for item in items:
        if intl >= SHOWCASE_INTERNATIONAL_MAX:
            break
        if item["origin"] == "international" and take(item):
            intl += 1
    return chosen


def write_showcase(db, items):
    picked = pick_showcase(items)
    if not picked:
        return
    try:
        db.collection("editorial_meta").document("showcase").set({
            "date": TODAY,
            "items": [{k: i[k] for k in ("id", "title", "excerpt", "source", "origin", "category")}
                      for i in picked],
            "updatedAt": firestore.SERVER_TIMESTAMP,
        })
        log.info("Showcase: %s", ", ".join(i["source"] for i in picked))
    except Exception as exc:
        log.warning("Showcase write failed (continuing): %s", exc)


# ----------------------------------------------------------------------------
# The daily analysis (the only Gemini use)
# ----------------------------------------------------------------------------
ANALYSIS_PROMPT = (
    "You prepare a daily briefing for Bangladesh Civil Service (BCS) WRITTEN-exam "
    "candidates from today's newspaper opinion pages. Below are {n} opinion "
    "pieces (editorials, op-eds, columns, analyses) published today, numbered "
    "[1]..[{n}], each with its paper and title.\n\n"
    "Write in BENGALI (except English vocabulary words):\n"
    "overview — 3 to 5 sentences: what today's opinion pages are mainly about.\n"
    "notable — the 4 to 6 pieces most worth a BCS candidate's time: "
    "{\"a\": <number>, \"why\": one sentence}.\n"
    "issues — the 3 to 6 MAJOR ISSUES being debated today, most important first. "
    "For each: \"title\" (short), \"summary\" (3 to 5 sentences: what the issue is, "
    "why it matters now, and the key facts and figures the pieces give), "
    "\"perspectives\" (one entry per piece that discusses it: {\"a\": <number>, "
    "\"view\": one sentence on that piece's argument or stance} — show where papers "
    "agree and where they differ), and \"exam_angle\" (one sentence: how this "
    "could appear in a BCS written paper — Bangladesh affairs, international "
    "affairs, economics, governance…).\n"
    "concepts — 4 to 8 conceptual or intellectual ideas the pieces argue with "
    "(theories, policy concepts, terms such as \"মধ্যম আয়ের ফাঁদ (middle-income "
    "trap)\", \"আইনের শাসন\", \"ব্লু ইকোনমি\"): {\"term\": as used, with the English "
    "term in brackets when there is one, \"explanation\": 2 to 4 plain sentences — "
    "the standard meaning, then how today's pieces use it, \"a\": [numbers]}.\n"
    "vocabulary — 15 to 20 advanced English words from the ENGLISH pieces only, "
    "useful for a BCS English paper: {\"word\": ..., \"meaning_bn\": precise Bengali "
    "meaning, \"a\": <number of the piece it is from>}. Empty if no piece is in "
    "English.\n\n"
    "Rules: issues and perspectives come ONLY from what the pieces say. Cite only "
    "piece numbers that exist. No hard news recap — this is about the arguments.\n\n"
    "RELEVANCE: give NO place — not in overview, notable, issues, perspectives, "
    "concepts or vocabulary — to pieces a BCS written candidate gains nothing "
    "from: memoirs, tributes and obituaries; personal or nostalgic essays; "
    "demands of one interest group (e.g. that a batch of registered candidates "
    "be appointed teachers, one cadre's pay or posting); local civic complaints "
    "about one town, office or service; religion, lifestyle, sport and "
    "entertainment. Use only pieces on national policy, the economy, governance, "
    "law and institutions, society at large, the environment and climate, "
    "science and technology policy, and international affairs.\n\n"
    "BALANCE: BCS written papers give international affairs as much weight as "
    "Bangladesh affairs. Pieces tagged [WORLD] are on geopolitics, international "
    "relations, the world order, wars and diplomacy. Whenever any piece covers "
    "them, at least TWO of the issues must be international — great-power "
    "rivalry, regional geopolitics (South Asia, Indo-Pacific, Bay of Bengal), the "
    "changing world order and multilateral bodies, wars and peace processes, and "
    "above all BANGLADESH'S FOREIGN RELATIONS (India, China, the US, Myanmar and "
    "the Rohingya, the Gulf, the EU, Japan; trade, water, border, connectivity). "
    "For those, exam_angle names the IR concept involved (balance of power, "
    "strategic autonomy, soft power, multilateralism…). Include IR terms among "
    "the concepts.\n\n"
    "Respond ONLY with valid JSON in exactly this shape:\n"
    '{"overview": "...", "notable": [{"a": 1, "why": "..."}], '
    '"issues": [{"title": "...", "summary": "...", "perspectives": [{"a": 1, "view": "..."}], '
    '"exam_angle": "..."}], "concepts": [{"term": "...", "explanation": "...", "a": [1]}], '
    '"vocabulary": [{"word": "...", "meaning_bn": "...", "a": 1}]}\n\n'
    "PIECES:\n{pieces}"
)

QA_BN_PROMPT = (
    "You are an examiner and model-answer writer for the Bangladesh Civil Service "
    "(BCS) WRITTEN exam. From today's opinion-page analysis below (issues, "
    "concepts and the facts the pieces gave), write 3 to 4 questions of the kind "
    "set in BCS written papers (Bangladesh affairs, international affairs, "
    "economics and governance) — each worth 10 to 15 marks — on today's most "
    "examinable issues and concepts, with a MODEL ANSWER for each, in BENGALI.\n\n"
    "At least ONE question (TWO when the analysis has two or more international "
    "issues) must be on international affairs — geopolitics, the world order or "
    "Bangladesh's foreign relations — with area \"international\".\n\n"
    "Write every answer by the FOCUS WRITING method BCS examiners reward:\n"
    "• Answer exactly what the question's verb asks (আলোচনা / বিশ্লেষণ / মূল্যায়ন / "
    "তুলনা) and cover every part of a multi-part question; length fits the marks "
    "(about 350 to 500 words for 15 marks).\n"
    "• intro (ভূমিকা): 3 to 4 sentences that place the topic in today's context "
    "and state the answer's line. quote: one relevant, REAL and correctly "
    "attributed quotation (a leader, scholar, constitution article, treaty or UN "
    "document) — an empty string if you are not sure it is genuine.\n"
    "• sections: 3 to 5, each with a short, specific heading (never just "
    "\"আলোচনা\") and 2 to 4 tight points or sentences under it. Back claims with "
    "data — figure, year and source (e.g. \"বিশ্বব্যাংক, ২০২৫\") — from the "
    "analysis or well-established facts; never invent numbers. Bring in the "
    "relevant framework: constitution articles, laws, SDGs, the Perspective Plan "
    "or Delta Plan, treaties, UN resolutions, IR theory.\n"
    "• table: where a comparison, timeline or set of figures reads better as a "
    "table, give that section a table {\"columns\": [...], \"rows\": [[...]]} "
    "(2 to 4 columns, 2 to 6 rows); one or two tables per answer at most.\n"
    "• recommendations: 3 to 5 short, concrete, actionable suggestions (সুপারিশ / "
    "করণীয়).\n"
    "• conclusion (উপসংহার): 2 to 3 forward-looking sentences, ending on "
    "Bangladesh's interest.\n"
    "Cite piece numbers like [2] where a fact comes from a piece. Formal exam "
    "Bengali. Questions should read like real BCS questions (\"… আলোচনা করুন।\", "
    "\"… বিশ্লেষণ করুন।\", \"… মূল্যায়ন করুন।\").\n\n"
    "Respond ONLY with valid JSON in exactly this shape:\n"
    '{"questions": [{"question": "...", "marks": 15, "area": "bangladesh|international|'
    'economy|governance|other", "answer": {"intro": "...", "quote": "...", "sections": '
    '[{"heading": "...", "text": "...", "table": {"columns": ["..."], "rows": [["..."]]}}], '
    '"recommendations": ["..."], "conclusion": "..."}, "a": [1, 2]}]}\n'
    '("table" only on the sections that have one.)\n\n'
    "ANALYSIS:\n{analysis}"
)

QA_EN_PROMPT = (
    "Below are BCS written-exam questions with model answers in Bengali. Render "
    "every question and answer in natural, exam-quality ENGLISH — the same number "
    "of questions in the same order, the same structure (intro, quote, the same "
    "body sections with headings and any tables, recommendations, conclusion), "
    "the same facts, marks and piece citations like [2]. A quotation first said "
    "in English goes back to its original wording. Write it as a strong "
    "candidate would in English, not as a word-for-word translation.\n\n"
    "Respond ONLY with valid JSON in exactly the same shape as the input:\n"
    '{"questions": [{"question": "...", "marks": 15, "area": "...", "answer": {"intro": "...", '
    '"quote": "...", "sections": [{"heading": "...", "text": "...", "table": {"columns": [], '
    '"rows": []}}], "recommendations": ["..."], "conclusion": "..."}, "a": [1]}]}\n\n'
    "INPUT:\n{qa}"
)


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _text(v, cap=4000):
    return plain_text(str(v or ""))[:cap]


def _refs(v, n):
    """Piece numbers that exist, from an int or a list."""
    items = v if isinstance(v, list) else [v]
    out = []
    for x in items:
        k = _int(x)
        if k is not None and 1 <= k <= n and k not in out:
            out.append(k)
    return out


def clean_analysis(data, n):
    """Keep only well-formed entries citing pieces that were sent. None when
    the core (issues) is missing."""
    if not isinstance(data, dict):
        return None
    issues = []
    for it in data.get("issues") or []:
        if not isinstance(it, dict):
            continue
        persp = []
        for p in it.get("perspectives") or []:
            if isinstance(p, dict) and _refs(p.get("a"), n) and _text(p.get("view")):
                persp.append({"a": _refs(p.get("a"), n)[0], "view": _text(p.get("view"), 600)})
        title, summary = _text(it.get("title"), 200), _text(it.get("summary"), 2500)
        if title and summary:
            issues.append({"title": title, "summary": summary, "perspectives": persp,
                           "exam_angle": _text(it.get("exam_angle"), 400)})
    if not issues:
        return None
    notable = [{"a": _refs(x.get("a"), n)[0], "why": _text(x.get("why"), 400)}
               for x in data.get("notable") or []
               if isinstance(x, dict) and _refs(x.get("a"), n) and _text(x.get("why"))]
    concepts = [{"term": _text(c.get("term"), 200), "explanation": _text(c.get("explanation"), 1500),
                 "a": _refs(c.get("a"), n)}
                for c in data.get("concepts") or []
                if isinstance(c, dict) and _text(c.get("term")) and _text(c.get("explanation"))]
    vocab = [{"word": _text(v.get("word"), 60), "meaning_bn": _text(v.get("meaning_bn"), 200),
              "a": (_refs(v.get("a"), n) or [None])[0]}
             for v in data.get("vocabulary") or []
             if isinstance(v, dict) and _text(v.get("word")) and _text(v.get("meaning_bn"))]
    return {"overview": _text(data.get("overview"), 2000), "notable": notable[:6],
            "issues": issues[:6], "concepts": concepts[:8], "vocabulary": vocab[:25]}


def _clean_table(t):
    """{columns, rows}: 2-5 columns, 1-8 rows, each row padded or cut to the
    column count — or None."""
    if not isinstance(t, dict):
        return None
    cols = [_text(c, 120) for c in (t.get("columns") or []) if _text(c, 120)][:5]
    if len(cols) < 2:
        return None
    rows = []
    for r in t.get("rows") or []:
        if isinstance(r, list):
            cells = [_text(c, 300) for c in r][:len(cols)]
            cells += [""] * (len(cols) - len(cells))
            if any(cells):
                rows.append(cells)
    return {"columns": cols, "rows": rows[:8]} if rows else None


def clean_qa(data, n):
    """Questions with a complete answer (intro, ≥1 section, conclusion)."""
    if not isinstance(data, dict):
        return None
    out = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict) or not isinstance(q.get("answer"), dict):
            continue
        ans = q["answer"]
        sections = []
        for s in ans.get("sections") or []:
            if not isinstance(s, dict):
                continue
            table = _clean_table(s.get("table"))
            if not (_text(s.get("text")) or table):
                continue
            sec = {"heading": _text(s.get("heading"), 200), "text": _text(s.get("text"), 4000)}
            if table:
                sec["table"] = table
            sections.append(sec)
        question, intro, conclusion = _text(q.get("question"), 600), _text(ans.get("intro")), _text(ans.get("conclusion"))
        if question and intro and sections and conclusion:
            marks = _int(q.get("marks"))
            out.append({"question": question,
                        "marks": marks if marks in range(5, 21) else 15,
                        "area": _text(q.get("area"), 40) or "other",
                        "answer": {"intro": intro, "quote": _text(ans.get("quote"), 400),
                                   "sections": sections[:6],
                                   "recommendations": [_text(r, 400) for r in (ans.get("recommendations") or [])
                                                       if isinstance(r, str) and _text(r)][:6],
                                   "conclusion": conclusion},
                        "a": _refs(q.get("a"), n)})
    return out[:4] or None


def todays_articles(col):
    """Every article dated today — this run's and any earlier run's. Link-only
    pieces (no text) are left out: nothing to analyse or to show on the
    showcase, and they must not trigger an analysis rebuild."""
    items = []
    for snap in _where(col, "date", "==", TODAY).stream():
        d = snap.to_dict() or {}
        if d.get("linkOnly"):
            continue
        items.append({"id": snap.id, "title": d.get("title", ""), "source": d.get("source", ""),
                      "origin": d.get("origin", ""), "author": d.get("author"),
                      "language": d.get("language", ""), "category": d.get("category", ""),
                      "excerpt": d.get("excerpt") or excerpt_of(d.get("fullText") or d.get("summary") or ""),
                      "fullText": d.get("fullText") or "",
                      "createdAt": d.get("createdAt")})
    return items


WORLD_CATEGORIES = {"World Politics", "Geopolitics", "War & Peace"}
DIGEST_WORLD_SEATS = 16         # of DIGEST_MAX_ARTICLES, kept for world affairs


def is_world(it):
    """An international paper, or a Bangladeshi piece on world affairs."""
    return it["origin"] == "international" or it.get("category") in WORLD_CATEGORIES


def _round_robin(items, limit):
    """Each paper's pieces take turns, so one prolific source cannot fill the call."""
    by_paper = {}
    for it in sorted(items, key=lambda i: i["source"]):
        by_paper.setdefault(it["source"], []).append(it)
    queues, out = list(by_paper.values()), []
    while len(out) < limit and any(queues):
        for q in queues:
            if q and len(out) < limit:
                out.append(q.pop(0))
    return out


def pick_for_digest(items):
    """Up to DIGEST_MAX_ARTICLES. World-affairs pieces take up to
    DIGEST_WORLD_SEATS seats first: with 17 national papers to 4 international
    ones they were crowded out, and BCS weighs international affairs as heavily
    as Bangladesh affairs. National pieces fill the rest."""
    usable = [it for it in items if it["fullText"]]
    world = _round_robin([it for it in usable if is_world(it)], DIGEST_WORLD_SEATS)
    taken = {it["id"] for it in world}
    rest = _round_robin([it for it in usable if it["id"] not in taken],
                        DIGEST_MAX_ARTICLES - len(world))
    return rest + world


def english_qa(gem, qa_bn, n):
    """English versions, two questions per request. One call for all four long
    answers came back unusable (2026-12-01: no English at all). A batch that
    fails is retried a question at a time; the set is kept only when every
    question has its English twin, so the app's toggle never pairs the wrong
    answers."""
    def render(batch):
        got = clean_qa(gem.call(QA_EN_PROMPT.replace("{qa}", json.dumps({"questions": batch}, ensure_ascii=False)),
                                temperature=0.3), n)
        return got if got and len(got) == len(batch) else None

    out = []
    for i in range(0, len(qa_bn), 2):
        batch = qa_bn[i:i + 2]
        got = render(batch)
        if got is None and len(batch) > 1:
            got = []
            for q in batch:
                one = render([q])
                if one is None:
                    got = None
                    break
                got += one
        if got is None:
            log.warning("English Q&A: question %d failed; the app shows Bengali only.", i + 1)
            return None
        out += got
    return out


def build_digest(db, gem, items):
    """Three Gemini requests → editorial_digests/{TODAY}. True when saved."""
    pieces = pick_for_digest(items)
    n = len(pieces)
    sections = [f"[{k}]{' [WORLD]' if is_world(p) else ''} {p['source']} — {p['title']}\n"
                f"{p['fullText'][:DIGEST_ARTICLE_CHARS]}"
                for k, p in enumerate(pieces, 1)]
    analysis = clean_analysis(gem.call(ANALYSIS_PROMPT.replace("{n}", str(n))
                                       .replace("{pieces}", "\n\n".join(sections)),
                                       temperature=0.3), n)
    if not analysis:
        log.error("Daily analysis: the analysis call failed or returned nothing usable.")
        return False

    # The Q&A call sees the analysis plus each piece's opening, so the answers
    # can quote real figures without the whole day's text being sent again.
    context = {"analysis": analysis,
               "pieces": [{"a": k, "paper": p["source"], "title": p["title"],
                           "opening": p["fullText"][:1200]} for k, p in enumerate(pieces, 1)]}
    qa_bn = clean_qa(gem.call(QA_BN_PROMPT.replace("{analysis}", json.dumps(context, ensure_ascii=False)),
                              temperature=0.4), n)
    qa_en = None
    if qa_bn:
        qa_en = english_qa(gem, qa_bn, n)
    else:
        log.warning("Daily analysis: no usable Bengali questions; saving the analysis alone.")

    db.collection("editorial_digests").document(TODAY).set({
        "date": TODAY,
        "articles": [{"n": k, "id": p["id"], "title": p["title"], "source": p["source"],
                      "origin": p["origin"], "author": p.get("author")}
                     for k, p in enumerate(pieces, 1)],
        "articleCount": len(items),
        **analysis,
        "qa": {"bn": qa_bn or [], "en": qa_en or []},
        "model": gem.model,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })
    db.collection("editorial_meta").document("digests").set(
        {"dates": firestore.ArrayUnion([TODAY])}, merge=True)
    log.info("Daily analysis saved: %d pieces, %d issues, %d concepts, %d words, %d/%d questions (bn/en)",
             n, len(analysis["issues"]), len(analysis["concepts"]), len(analysis["vocabulary"]),
             len(qa_bn or []), len(qa_en or []))
    return True


def digest_needed(db, items):
    """Build when there is none for today, or DIGEST_REBUILD_NEW+ articles
    arrived since (the evening run) — so the day's later pieces reach it too."""
    if len(items) < DIGEST_MIN_ARTICLES:
        log.info("Daily analysis: only %d article(s) today (need %d); skipped.",
                 len(items), DIGEST_MIN_ARTICLES)
        return False
    snap = db.collection("editorial_digests").document(TODAY).get()
    if not snap.exists:
        return True
    had = (snap.to_dict() or {}).get("articleCount", 0)
    if len(items) >= had + DIGEST_REBUILD_NEW:
        log.info("Daily analysis: %d articles now, %d when it was written; rebuilding.", len(items), had)
        return True
    log.info("Daily analysis for %s is up to date.", TODAY)
    return False


# ----------------------------------------------------------------------------
# Phone notifications (Android app, FCM topics; see the app's lib/push.js)
# ----------------------------------------------------------------------------
def send_push(db, topic, title, body, link):
    """One request to an FCM topic (free), logged in pushLog like the admin
    panel's sends. A failure is logged and never fails the run."""
    try:
        msg_id = messaging.send(messaging.Message(
            topic=topic,
            notification=messaging.Notification(title=title, body=body),
            data={"link": link},
            android=messaging.AndroidConfig(
                priority="high",
                ttl=12 * 3600,
                notification=messaging.AndroidNotification(
                    channel_id="updates", icon="ic_stat_notify", color="#1B5E20"),
            ),
        ))
        db.collection("pushLog").add({
            "audience": topic, "title": title, "body": body, "link": link,
            "source": "editorial", "messageId": msg_id,
            "at": firestore.SERVER_TIMESTAMP,
        })
        log.info("Push sent to %s: %s", topic, title)
    except Exception as exc:
        log.warning("Push to %s failed (continuing): %s", topic, exc)


# Two notifications a day, to every phone (topic "all" — free, trial and
# premium alike): the editorials once the morning is under way, the analysis in
# late morning. Each goes out at most once a day (pushMeta/editorial, Admin
# SDK only) and only from its hour on — the 04:10 collect must not wake anyone.
# tick.yml runs an announce-only pass at 07:10; the analysis one goes out at the
# end of the 11:10 run that builds it (about 11:30). Every run checks, so a day
# whose articles or analysis come late is still announced.
EDITORIAL_PUSH_HOUR = 7   # BST: "today's editorials are in"
ANALYSIS_PUSH_HOUR = 11   # BST: "today's analysis is ready" (as soon as it is built)


def bst_hour():
    return (time.gmtime().tm_hour + 6) % 24


def bn_digits(n):
    return str(n).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def announce_due(db, items):
    """Send whichever of today's two notifications is due and not yet sent.
    EDITORIAL_PUSH=0 turns both off."""
    if os.environ.get("EDITORIAL_PUSH", "1") == "0":
        return
    hour = bst_hour()
    ref = db.collection("pushMeta").document("editorial")
    try:
        sent = ref.get().to_dict() or {}
    except Exception as exc:
        log.warning("Could not read pushMeta (no notification this run): %s", exc)
        return
    if hour >= EDITORIAL_PUSH_HOUR and items and sent.get("editorial") != TODAY:
        send_push(db, "all", "📰 আজকের সম্পাদকীয় এসেছে",
                  f"দেশি-বিদেশি পত্রিকার আজকের {bn_digits(len(items))}টি সম্পাদকীয় ও মতামত — কঠিন শব্দের মানেসহ পড়ে নিন।",
                  "/app/editorial")
        ref.set({"editorial": TODAY}, merge=True)
    if hour >= ANALYSIS_PUSH_HOUR and sent.get("analysis") != TODAY             and db.collection("editorial_digests").document(TODAY).get().exists:
        send_push(db, "all", "🧭 আজকের সম্পাদকীয় বিশ্লেষণ প্রস্তুত",
                  "আজকের সম্পাদকীয়গুলোর মূল বিষয়, কোন পত্রিকা কী বলছে, আর লিখিত পরীক্ষার নমুনা প্রশ্ন-উত্তর।",
                  "/app/editorial/analysis")
        ref.set({"analysis": TODAY}, merge=True)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    db = init_firebase()
    col = db.collection("editorials")

    # tick.yml at 07:10 / 15:10: notifications only, no crawl.
    if os.environ.get("EDITORIAL_ANALYSIS", "1") == "announce":
        announce_due(db, todays_articles(col))
        return

    try:
        purge_old(db, col)
    except Exception as exc:
        log.warning("Purge failed (continuing): %s", exc)

    started = time.time()
    candidates = collect_candidates()
    log.info("Collected %d candidate article(s) in %.0fs", len(candidates), time.time() - started)

    # Pieces an admin removed in the panel (/admin/editorial): their docs are
    # deleted, so dedupe alone would let the next run save them again from the
    # same section page. The panel adds each removed id here.
    try:
        removed = set((db.collection("editorial_meta").document("removed").get().to_dict() or {}).get("ids") or [])
    except Exception as exc:
        log.warning("Could not read the removed-articles list (continuing): %s", exc)
        removed = set()

    saved = skipped = 0
    per_source = {}
    indexed = False
    for item in candidates:
        if saved >= MAX_TOTAL:
            log.info("Reached MAX_TOTAL=%d; stopping.", MAX_TOTAL)
            break
        if per_source.get(item["source"], 0) >= MAX_PER_SOURCE:
            continue
        doc_id = hashlib.sha1(item["url"].encode("utf-8")).hexdigest()[:20]
        if doc_id in removed or col.document(doc_id).get().exists:
            skipped += 1
            continue

        if item["link_only"]:
            # The paper blocks automated readers (Jugantor: 403 on every article
            # page, while its robots.txt allows all). Title and link only: the
            # student reads it on the paper's site; the analysis, which needs
            # the text, leaves it out (todays_articles skips linkOnly).
            if off_topic(item["title"], "", ""):
                log.info("Off topic, skipping: [%s] %s", item["source"], item["title"][:60])
                skipped += 1
                continue
            col.document(doc_id).set({
                "title": item["title"], "articleUrl": item["url"], "source": item["source"],
                "origin": item["origin"], "author": None,
                "articleType": article_type(item["url"], item["kind"]),
                "category": item["category"], "language": item["lang"],
                "excerpt": "", "fullText": "", "linkOnly": True,
                "date": TODAY, "createdAt": firestore.SERVER_TIMESTAMP,
            })
            saved += 1
            per_source[item["source"]] = per_source.get(item["source"], 0) + 1
            log.info("Saved (link only) [%s] %s", item["source"], item["title"][:70])
            continue

        meta = {}
        text, author, meta_title = extract_article(item["url"], meta)
        author = item.get("author") or author
        if not item.get("no_date_check") and too_old(meta.get("date")):
            log.info("Older than %d days (%s), skipping: %s", OLDEST_DAYS, meta.get("date"), item["url"][:80])
            skipped += 1
            continue
        # html-scraped feeds start title-less; a feed title that was nothing but
        # markup also cleans down to "" and falls back to the page's own title.
        if not item["title"]:
            # page titles carry the paper's name: "… | | বাংলাদেশ প্রতিদিন"
            item["title"] = re.split(r"\s+\|", meta_title)[0].strip()
        if len(text) < MIN_ARTICLE_CHARS or not item["title"]:
            log.info("Too short / paywalled, skipping: %s", (item["title"] or item["url"])[:60])
            skipped += 1
            continue
        # A mis-decoded page reads as gibberish to a student. Drop it loudly —
        # a spike in these means a source changed how it declares its charset.
        if looks_mojibake(text) or looks_mojibake(item["title"]):
            log.warning("Garbled text (encoding), skipping: [%s] %s", item["source"], item["url"][:80])
            skipped += 1
            continue
        if off_topic(item["title"], author, text):
            log.info("Off topic, skipping: [%s] %s", item["source"], item["title"][:60])
            skipped += 1
            continue
        # html-sourced items arrive uncategorised; the page title + opening say more.
        if not item["category"] or item["category"] == "Public Policy":
            category, _score = match_category(f"{item['title']} {text[:1500]}")
            item["category"] = category or item["category"]

        col.document(doc_id).set({
            "title": item["title"],
            "articleUrl": item["url"],
            "source": item["source"],
            "origin": item["origin"],  # "national" | "international" toggle
            "author": author or None,
            "articleType": article_type(item["url"], item["kind"]),
            "category": item["category"],
            "language": detect_language(text),
            "excerpt": excerpt_of(text),
            "fullText": text[:MAX_FULLTEXT_CHARS],
            "date": TODAY,
            "createdAt": firestore.SERVER_TIMESTAMP,
        })
        saved += 1
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        # The archive index (one small doc listing the days that have articles)
        # is updated with the FIRST save, not at the end: a run cut short used
        # to leave its day's articles saved but missing from the archive.
        if not indexed:
            db.collection("editorial_meta").document("days").set(
                {"dates": firestore.ArrayUnion([TODAY])}, merge=True)
            indexed = True
        log.info("Saved [%s] %s", item["source"], item["title"][:70])

    log.info("Articles: saved=%d skipped=%d in %.0fs", saved, skipped, time.time() - started)

    items = todays_articles(col)
    if saved:
        write_showcase(db, items)

    # The early-morning run only collects: Gemini calls wait for the 11:47 BST
    # run, when US demand (and 503 "high demand") is lowest. See main.yml.
    if os.environ.get("EDITORIAL_ANALYSIS", "1") == "0":
        log.info("Collect-only run (EDITORIAL_ANALYSIS=0); the analysis is written later today.")
        announce_due(db, items)
        return
    if not digest_needed(db, items):
        announce_due(db, items)
        return
    keys = gemini_keys("GEMINI_API_KEY", "GEMINI_API_KEY_FALLBACK")
    if not keys:
        log.error("No GEMINI_API_KEY: the daily analysis cannot be written.")
        sys.exit(1)
    gem = GeminiSession(keys, MAX_GEMINI_CALLS, GEMINI_MODEL,
                        cooldown=GEMINI_COOLDOWN_SECONDS, label="EDITORIAL")
    ok = not gem.stopped and build_digest(db, gem, items)
    announce_due(db, items)
    log.info("Done. articles saved=%d, analysis=%s, gemini_requests=%d key=%s",
             saved, "saved" if ok else "FAILED", gem.stats.requests, gem.key_name)
    if not ok:
        # Red in Actions, with the cause in the last line. The articles are
        # already saved; only the analysis is missing.
        log.error("FAILED: daily analysis not written. Last Gemini error: %s",
                  (gem.stats.last_error or "n/a")[:300])
        sys.exit(1)


if __name__ == "__main__":
    main()
