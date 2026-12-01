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
from urllib.parse import quote, urlparse

import requests

from firebase_admin import firestore

from sources import FEEDS, TOPIC_KEYWORDS, GNEWS_OPINION_TERMS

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
MAX_PER_SOURCE = int(os.environ.get("MAX_PER_SOURCE", "3"))
MAX_TOTAL = int(os.environ.get("MAX_TOTAL", "40"))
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
        if link not in seen:
            seen.add(link)
            links.append(link)
    return links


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
    if len(parts) < 2:
        return False
    last = parts[-1].lower()
    return last not in _SECTION_WORDS and len(last) >= 5


def article_type(url, kind):
    """editorial | op-ed | column | analysis — from the URL when it says, else
    the feed's own kind."""
    path = urlparse(url).path.lower()
    if "sub-editorial" in path or "/op-ed" in path:
        return "op-ed"
    if "/editorial" in path:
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
    return re.compile(r"\b" + esc)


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


def collect_candidates():
    """[{url, title, source, lang, origin, category, kind}] across all feeds."""
    candidates = []
    for feed in FEEDS:
        base = {"source": feed["name"], "lang": feed["lang"], "origin": feed["origin"],
                "kind": feed.get("kind", "op-ed")}
        if feed["type"] == "html":
            try:
                links = fetch_html_links(feed)
            except Exception as exc:
                log.warning("Feed failed [%s]: %s", feed["name"], exc)
                continue
            for link in links[:MAX_PER_SOURCE]:
                candidates.append({**base, "url": link, "title": "",
                                   "category": feed["default_category"]})
            log.info("Feed [%s]: kept %d item(s)", feed["name"], min(len(links), MAX_PER_SOURCE))
            continue

        url = feed["url"] if feed["type"] == "rss" else gnews_url(feed)
        try:
            parsed = fetch_feed(url)
        except Exception as exc:
            log.warning("Feed failed [%s]: %s", feed["name"], exc)
            continue
        taken = 0
        for entry in parsed.entries:
            if taken >= MAX_PER_SOURCE:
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
    "Each answer: 250 to 400 words, structured as an introduction (ভূমিকা), 2 to 4 "
    "body sections each with a short heading, and a conclusion (উপসংহার). Use the "
    "facts and figures the analysis gives, cite piece numbers like [2] where a "
    "fact comes from a piece, and add standard background a good candidate would "
    "know. Write in formal exam Bengali. Questions should read like real BCS "
    "questions (\"… আলোচনা করুন।\", \"… বিশ্লেষণ করুন।\", \"… মূল্যায়ন করুন।\").\n\n"
    "Respond ONLY with valid JSON in exactly this shape:\n"
    '{"questions": [{"question": "...", "marks": 15, "area": "bangladesh|international|'
    'economy|governance|other", "answer": {"intro": "...", "sections": [{"heading": "...", '
    '"text": "..."}], "conclusion": "..."}, "a": [1, 2]}]}\n\n'
    "ANALYSIS:\n{analysis}"
)

QA_EN_PROMPT = (
    "Below are BCS written-exam questions with model answers in Bengali. Render "
    "every question and answer in natural, exam-quality ENGLISH — the same number "
    "of questions in the same order, the same structure (intro, the same body "
    "sections with headings, conclusion), the same facts, marks and piece "
    "citations like [2]. Write it as a strong candidate would in English, not as "
    "a word-for-word translation.\n\n"
    "Respond ONLY with valid JSON in exactly the same shape as the input:\n"
    '{"questions": [{"question": "...", "marks": 15, "area": "...", "answer": {"intro": "...", '
    '"sections": [{"heading": "...", "text": "..."}], "conclusion": "..."}, "a": [1]}]}\n\n'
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


def clean_qa(data, n):
    """Questions with a complete answer (intro, ≥1 section, conclusion)."""
    if not isinstance(data, dict):
        return None
    out = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict) or not isinstance(q.get("answer"), dict):
            continue
        ans = q["answer"]
        sections = [{"heading": _text(s.get("heading"), 200), "text": _text(s.get("text"), 4000)}
                    for s in ans.get("sections") or [] if isinstance(s, dict) and _text(s.get("text"))]
        question, intro, conclusion = _text(q.get("question"), 600), _text(ans.get("intro")), _text(ans.get("conclusion"))
        if question and intro and sections and conclusion:
            marks = _int(q.get("marks"))
            out.append({"question": question,
                        "marks": marks if marks in range(5, 21) else 15,
                        "area": _text(q.get("area"), 40) or "other",
                        "answer": {"intro": intro, "sections": sections[:5], "conclusion": conclusion},
                        "a": _refs(q.get("a"), n)})
    return out[:4] or None


def todays_articles(col):
    """Every article dated today — this run's and any earlier run's."""
    items = []
    for snap in _where(col, "date", "==", TODAY).stream():
        d = snap.to_dict() or {}
        items.append({"id": snap.id, "title": d.get("title", ""), "source": d.get("source", ""),
                      "origin": d.get("origin", ""), "author": d.get("author"),
                      "language": d.get("language", ""), "category": d.get("category", ""),
                      "excerpt": d.get("excerpt") or excerpt_of(d.get("fullText") or d.get("summary") or ""),
                      "fullText": d.get("fullText") or "",
                      "createdAt": d.get("createdAt")})
    return items


def pick_for_digest(items):
    """Up to DIGEST_MAX_ARTICLES, spread across papers: each paper's pieces
    take turns, national first, so one prolific source cannot fill the call."""
    by_paper = {}
    for it in sorted(items, key=lambda i: (i["origin"] != "national", i["source"])):
        if it["fullText"]:
            by_paper.setdefault(it["source"], []).append(it)
    queues, out = list(by_paper.values()), []
    while len(out) < DIGEST_MAX_ARTICLES and any(queues):
        for q in queues:
            if q and len(out) < DIGEST_MAX_ARTICLES:
                out.append(q.pop(0))
    return out


def build_digest(db, gem, items):
    """Three Gemini requests → editorial_digests/{TODAY}. True when saved."""
    pieces = pick_for_digest(items)
    n = len(pieces)
    sections = [f"[{k}] {p['source']} — {p['title']}\n{p['fullText'][:DIGEST_ARTICLE_CHARS]}"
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
        qa_en = clean_qa(gem.call(QA_EN_PROMPT.replace("{qa}", json.dumps({"questions": qa_bn}, ensure_ascii=False)),
                                  temperature=0.3), n)
        # An English set that lost questions or reordered them would pair the
        # wrong answers in the app's language toggle — drop it rather.
        if qa_en and len(qa_en) != len(qa_bn):
            log.warning("English Q&A has %d questions for %d Bengali; dropping it.", len(qa_en), len(qa_bn))
            qa_en = None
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
# Main
# ----------------------------------------------------------------------------
def main():
    db = init_firebase()
    col = db.collection("editorials")

    try:
        purge_old(db, col)
    except Exception as exc:
        log.warning("Purge failed (continuing): %s", exc)

    started = time.time()
    candidates = collect_candidates()
    log.info("Collected %d candidate article(s) in %.0fs", len(candidates), time.time() - started)

    saved = skipped = 0
    indexed = False
    for item in candidates:
        if saved >= MAX_TOTAL:
            log.info("Reached MAX_TOTAL=%d; stopping.", MAX_TOTAL)
            break
        doc_id = hashlib.sha1(item["url"].encode("utf-8")).hexdigest()[:20]
        if col.document(doc_id).get().exists:
            skipped += 1
            continue

        text, author, meta_title = extract_article(item["url"])
        # html-scraped feeds start title-less; a feed title that was nothing but
        # markup also cleans down to "" and falls back to the page's own title.
        if not item["title"]:
            item["title"] = meta_title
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
        return
    if not digest_needed(db, items):
        return
    keys = gemini_keys("GEMINI_API_KEY", "GEMINI_API_KEY_FALLBACK")
    if not keys:
        log.error("No GEMINI_API_KEY: the daily analysis cannot be written.")
        sys.exit(1)
    gem = GeminiSession(keys, MAX_GEMINI_CALLS, GEMINI_MODEL,
                        cooldown=GEMINI_COOLDOWN_SECONDS, label="EDITORIAL")
    ok = not gem.stopped and build_digest(db, gem, items)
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
