"""
Current-Affairs Aggregator — BCS Mentor
=======================================
Feeds the app's সাম্প্রতিক আপডেট section: one note per EVENT, written from
several newspapers' reports of it, each fact cited, with MCQs for the quizzes.

Two modes, run on a schedule by .github/workflows/updates.yml:

  python updates.py collect     (4x a day — no Gemini at all)
      Gather headlines from question-shaped Google News searches, newspapers'
      own feeds and per-paper searches (update_sources.py), drop blocked
      titles, and file every unseen headline in `update_pool`.

  python updates.py process     (twice a day, midday and night)
      Run one more collect, then:
        1. GROUP the unprocessed headlines into stories WITHOUT a model call:
           a small local multilingual embedding model (fastembed, ~0.5 GB,
           cached by the workflow) turns each headline into a vector, and
           average-linkage clustering joins headlines that say the same thing —
           the same appointment in eight papers becomes one unit. A day's
           ~1,600 headlines become ~1,300 units in a fraction of a second.
        2. RANK the units for free: how many papers carried the story, fact-
           shaped words, figures, whether a question-shaped search found it.
        3. ONE Gemini call judges the top EVENT_CANDIDATES units against the
           exam rubric, merges units that are one event (a Bangla and an
           English report of it, which the small model keeps apart), and marks
           events already published.
        4. For the best events, READ up to three member articles — preferring
           distinct papers whose pages can be fetched — and ONE Gemini call per
           event writes the note from all of them together: a Bengali headline,
           facts tagged with the article numbers they came from, optional
           background facts, figures the sources disagree on, and 2-3 MCQs.
        5. VALIDATE in code (refs exist, MCQs have four distinct options and an
           in-range answer tied to a surviving fact) and save as a DRAFT.

Why this shape:
  • Newspapers cannot all be read. Several block datacenter IPs or publish no
    feed (see update_sources.py), but nearly all of them reach Google News as
    headlines. Clustering needs only headlines, so every paper still counts as
    a source; full text is needed only for the few articles a note is written
    from, and the reader picks the members that CAN be fetched.
  • Citations are never written by the model. Which article is [১] is decided
    here, from the articles actually read; the model may only cite those
    numbers, and a fact citing nothing is dropped. The cluster's other members
    are listed as "also reported by" — straight from the pool, not generated.
  • A student MEMORISES these, so everything lands as a draft for a human to
    approve (daily, at /admin/updates). AUTO_PUBLISH exists but is off.

Quota (Gemini free tier is metered per Google Cloud PROJECT, not per key):
  collect  0 calls
  process  1 event call + 1 note call per NOTES_PER_CALL (3) events
  There is NO fixed number of events: every event the rubric scores
  UPDATES_MIN_SCORE or more is written, three to a request. A busy day of 30
  events across two runs ≈ 2 + 10 = 12 requests; one that cannot be written
  (quota, a failed call) is carried to the next run, never dropped. Every
  request is counted by GeminiStats.
  Measured 2026-11-30 on a real collect (1,611 headlines): the free ranking put
  the day's examinable events — an appointment, remittance figures, two MoUs,
  a climate-finance grant, a national award — inside its top 60.

Environment variables:
  UPDATES_GEMINI_API_KEY   preferred — from a SEPARATE AI Studio project, so
                           this cannot eat the editorial pipeline's quota
  GEMINI_API_KEY           fallback when the above is unset
  FIREBASE_SERVICE_ACCOUNT required (raw JSON of the service-account key)
  GEMINI_MODEL             optional model override
  UPDATES_MAX_ITEMS        default 30  (runaway guard per run; the rest carry over)
  UPDATES_MAX_GEMINI_CALLS default 20  (per run)
  UPDATES_MIN_SCORE        default 6   (0-10 bar for an event to be written)
  UPDATES_GROUP_TAU        default 0.70 (cosine similarity that joins headlines)
  UPDATES_GROUP_TAU_EN     default 0.85 (the same, between two English headlines)
  UPDATES_AUTO_PUBLISH     default "0" ("1" skips the approval step)

On quota failures (history worth keeping): the editorial account once ran on
prepaid credits that drained, and its 429s carried no "PerDay" marker, so they
were slept off for ~40 minutes a run. GeminiStats counts real requests and
budgets back-off; QuotaBlocked stops the run instead of sleeping through it.
"""

import datetime as dt
import hashlib
import os
import re
import sys
import time

from google import genai

from common import (
    log, init_firebase, fetch_feed, gnews_search_url, resolve_gnews_link,
    extract_article, plain_text, looks_mojibake, entry_age_hours, today_bst,
    period_fields, pick_model, generate_json, gemini_keys, GeminiStats,
    ModelUnavailable, DailyQuotaExhausted, QuotaBlocked,
)
from update_sources import (
    EXAM_QUERIES, NEWS_FEEDS, PAPER_FEEDS, PAPER_SEARCHES, PAPER_FACT_TERMS,
    PAPER_SEARCH_WINDOW, BLOCK_PATTERNS, SEARCH_WINDOW,
)

from firebase_admin import firestore

# Prefer this pipeline's own key; fall back to the shared one. Either variable
# may hold several comma-separated keys, tried in order.
API_KEYS = gemini_keys("UPDATES_GEMINI_API_KEY", "GEMINI_API_KEY")
OWN_KEY = bool(os.environ.get("UPDATES_GEMINI_API_KEY"))

MAX_ITEMS = int(os.environ.get("UPDATES_MAX_ITEMS", "30"))   # runaway guard, not a quota
NOTES_PER_CALL = 3            # events written per Gemini request
MAX_GEMINI_CALLS = int(os.environ.get("UPDATES_MAX_GEMINI_CALLS", "20"))
MIN_SCORE = int(os.environ.get("UPDATES_MIN_SCORE", "6"))
GROUP_TAU = float(os.environ.get("UPDATES_GROUP_TAU", "0.70"))
GROUP_TAU_EN = float(os.environ.get("UPDATES_GROUP_TAU_EN", "0.85"))
AUTO_PUBLISH = os.environ.get("UPDATES_AUTO_PUBLISH", "0") == "1"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "")

POOL = "update_pool"
# Multilingual static embeddings (Model2Vec), 101 languages including Bengali.
# Chosen by test on real headlines, 2026-11-30: paraphrase-multilingual-MiniLM
# (no Bengali in its training) lumped 494 unrelated Bangla headlines together;
# this one kept every multi-paper group to a single story at tau 0.70.
EMBED_MODEL = "minishlab/potion-multilingual-128M"
EMBED_CACHE = os.path.expanduser(os.environ.get("FASTEMBED_CACHE_PATH", "")) or None
EVENT_CANDIDATES = 200        # ranked units offered to the one event call
EVENT_MIN = 5                 # the event call returns only units scoring this or more
INTL_RESERVE = 60             # of those, places kept for international stories
DUP_TAU = 0.70                # headline similarity that flags a possible duplicate
LOOKBACK_HOURS = 36           # unprocessed headlines a process run considers
POOL_TTL_DAYS = 4             # pool rows kept this long, for de-duplication
FEED_MAX_AGE_HOURS = 36       # paper/wire feed items older than this are skipped
MAX_READ = 3                  # articles read per cluster
ARTICLE_CHARS = 5000          # per article; ≤ 3 events × 3 articles per request
MIN_ARTICLE_CHARS = 400
GEMINI_COOLDOWN_SECONDS = 6
MAX_CONSECUTIVE_FAILURES = int(os.environ.get("MAX_CONSECUTIVE_FAILURES", "5"))

CATEGORIES = ("bangladesh", "international", "science", "economy", "environment", "sports")
NOTE_TYPES = ("appointment", "index", "award", "agreement", "project", "economy",
              "law", "sports", "science", "environment", "election", "statistics",
              "day", "membership", "defence", "peace", "culture", "other")

# ----------------------------------------------------------------------------
# The relevance rubric — shared by triage, clustering and note writing.
#
# Written as a rubric with worked examples rather than an instruction, because
# "is this important?" and "would this be an exam question?" are very different
# judgements and the model defaults to the first one. Every example below is a
# real shape of question that appears in BCS/bank preliminaries.
# ----------------------------------------------------------------------------
RUBRIC = (
    "Readers are candidates for Bangladeshi competitive job exams (BCS "
    "preliminary, bank recruitment, NTRCA). They MEMORISE what is written, so "
    "a vague, undated or unverifiable fact is worse than none.\n\n"
    "SCORE = how likely a fact from this news is to appear as a multiple-choice "
    "question in the next two years.\n"
    "8-10 — the staple of current-affairs questions:\n"
    "  • Who now holds an office (chief justice, governor, UN secretary-general,\n"
    "    vice-chancellor, ambassador, chairman of a commission)\n"
    "  • A country's rank or score in a named global index or report\n"
    "  • A named award and its winner (Nobel, Ekushey Padak, Booker, Oscar)\n"
    "  • A treaty, MoU or summit: who signed it, where, when, about what\n"
    "  • A first/largest/longest achievement, or a broken record\n"
    "  • A named national project inaugurated (bridge, tunnel, metro, plant)\n"
    "  • A new law, ordinance, commission or institution established\n"
    "  • Headline economic figures: reserves, remittance, GDP growth, inflation\n"
    "  • A national budget, economic survey or development plan: its size,\n"
    "    largest allocations, per-capita income, plan period\n"
    "  • Official statistics: census or BBS survey results (literacy, life\n"
    "    expectancy, poverty, unemployment), public exam pass rates\n"
    "  • Who won an election, at home or abroad; a new head of state or government\n"
    "  • A country joining or leaving an international organisation or bloc\n"
    "  • The theme (প্রতিপাদ্য) of an international or national day\n"
    "  • A WHO/UN certification or declaration (disease-free, heritage listing,\n"
    "    a new convention)\n"
    "  • A world championship or Olympic title and who won it; tennis Grand Slam\n"
    "    singles, Ballon d'Or, Champions League, Asia Cup and other major cricket\n"
    "    tournaments; a national athletics record or 'fastest man/woman'\n"
    "  • A named joint military exercise and its participants\n"
    "  • A ceasefire or peace deal: parties, place, mediator\n"
    "  • A national service or technology launched (5G, e-passport), a first\n"
    "    law on AI or a comparable technology\n"
    "  • Top prizes at major film festivals, Miss Universe, a dictionary's word\n"
    "    of the year\n"
    "4-7 — real substance, weaker odds: policy decisions without numbers, "
    "bilateral visits, sector reports, notable deaths, a major disaster's scale "
    "(earthquake magnitude, cyclone category).\n"
    "0-3 — never examinable however prominent: crime, accidents, fires, court "
    "hearings, arrests; party politics, rallies, statements, allegations; match "
    "reports, previews, transfers; weather, local grievances, human interest; "
    "opinion; job advertisements and company press releases; speculation about "
    "the future.\n"
)

EVENTS_PROMPT = (
    RUBRIC +
    "\nBelow are numbered news STORIES. Each line is one story already grouped "
    "across newspapers: how many papers carried it, then a representative "
    "headline (and sometimes a second wording). Judge each from its headline.\n\n"
    "Return EVENTS: one event = one specific development (one appointment, one "
    "index release, one agreement). When several lines are the same development "
    "— typically a Bangla and an English report, or two wordings the grouping "
    "kept apart — put their numbers in ONE event. Two different developments "
    "never share an event, even on the same topic.\n"
    "Include ONLY events scoring {min} or more; leave everything else out. An "
    "empty list is a valid answer.\n"
    "Mark \"repeat\": true when the event was ALREADY PUBLISHED (list below) "
    "and these stories add no new examinable fact.\n\n"
    "Respond ONLY with valid JSON in exactly this shape:\n"
    '{"events": [{"ids": [<number>, ...], "topic": "<short English label>", '
    '"category": "<category>", "score": <0-10>, "repeat": <true|false>}]}\n'
    "category is exactly one of: bangladesh | international | science | "
    "economy | environment | sports.\n\n"
    "ALREADY PUBLISHED (last 3 days):\n{recent}\n\n"
    "STORIES:\n{lines}"
)

NOTE_PROMPT = (
    RUBRIC +
    "\nYou are given {k} EVENTS. Each event has its own newspaper articles, "
    "numbered [1], [2]… WITHIN that event. Write one current-affairs note in "
    "BENGALI for EACH event, from that event's articles only — never carry a "
    "fact from one event's articles into another's note. Within an event, "
    "article [1] defines the event; if another of its articles reports a "
    "DIFFERENT development, ignore that article entirely.\n\n"
    "For each note:\n"
    "FACTS — 3 to 7 items. Each is ONE self-contained, memorisable fact carrying "
    "a name, number, rank, date or place. Tag each with the numbers of the "
    "event's articles that state it (\"refs\"). Use ONLY what the articles state. Write "
    "full names on first use, figures in Bengali digits with units (\"২১.৪ "
    "বিলিয়ন ডলার\"), and ABSOLUTE dates (\"২৮ নভেম্বর ২০২৬\") — never \"আজ\", "
    "\"গতকাল\" or \"সম্প্রতি\", because students read this months later.\n"
    "Make sure these are covered whenever the articles give them:\n"
    "  appointment — name, post, ordinal (কততম), predecessor, appointed by, date\n"
    "  index/report — index name, publisher, Bangladesh's rank OUT OF how many, "
    "score, previous rank, top and bottom country\n"
    "  award — award, winner, for what, edition, conferred by\n"
    "  agreement/summit — parties, place, date, subject, edition, theme\n"
    "  project — name, length/capacity, cost, financier, location, first/largest\n"
    "  economy — value with unit, period covered, reporting institution, change\n"
    "  sports — competition, edition, winner and runner-up, venue, records\n"
    "  budget/survey — total size, largest sectors, headline figures, period\n"
    "  statistics — the figure, its year, the agency that measured it\n"
    "  election — country, winner and party, office, date, how many terms\n"
    "  day — the day, its date, this year's theme, which edition\n"
    "  membership — organisation, country joining/leaving, total members now\n"
    "  exercise — name, participating countries, place, edition\n"
    "  ceasefire/peace deal — parties, place, mediator, date\n\n"
    "REMEMBER — 0 to 2 short background facts NOT in the articles but directly "
    "useful for an exam question on this event (e.g. an organisation's "
    "headquarters or founding year). Only facts you are certain of; when in "
    "doubt, leave the list empty. These are shown flagged for verification.\n\n"
    "CONFLICTS — if the articles disagree on a figure, name or date, describe "
    "it in one Bengali sentence each (\"[১] বলছে …, [২] বলছে …\"). Otherwise "
    "an empty list.\n\n"
    "MCQS — 2 or 3 Bengali multiple-choice questions, each built on ONE of your "
    "facts (\"fact\" = its 0-based index in facts). Four options of the SAME "
    "kind (four names, four close numbers, four countries); never \"সবগুলো\" "
    "or \"কোনোটিই নয়\"; exactly one correct; \"answer\" is its 0-based index. "
    "Put the year in the question when the fact can change (\"২০২৬ সালের "
    "বৈশ্বিক ক্ষুধা সূচকে বাংলাদেশের অবস্থান কত?\").\n\n"
    "title: one factual Bengali headline under 15 words naming the development.\n"
    "type: one of appointment | index | award | agreement | project | economy | "
    "law | sports | science | environment | election | statistics | day | "
    "membership | defence | peace | culture | other.\n"
    "category: one of bangladesh | international | science | economy | "
    "environment | sports.\n\n"
    "Respond ONLY with valid JSON in exactly this shape, one entry per event, "
    "\"event\" being its EVENT number:\n"
    '{"notes": [{"event": 1, "title": "...", "type": "...", "category": "...", '
    '"facts": [{"text": "...", "refs": [1, 2]}], '
    '"remember": ["..."], "conflicts": ["..."], '
    '"mcqs": [{"question": "...", "options": ["...", "...", "...", "..."], '
    '"answer": 0, "fact": 0}]}]}\n\n'
    "{events}"
)


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

# A note nobody can be examined on is a note with no number, no date and no
# proper noun. Bengali digits, Latin digits, or a capitalised/Bengali name.
_FACT_RE = re.compile(r"[0-9০-৯]|[A-Z][a-z]{2,}")


def has_concrete_fact(points):
    """At least half the bullets must contain something memorisable."""
    if not points:
        return False
    solid = sum(1 for p in points if _FACT_RE.search(p))
    return solid >= max(1, len(points) // 2)


def _block_pattern(p):
    """ASCII patterns match on word boundaries so short ones ("vs", "nba")
    cannot fire inside an unrelated word or a URL. Bengali has no word
    boundaries usable by `re`, so those match as substrings — which is correct
    for a language that glues suffixes onto stems (নিহতের, গ্রেপ্তারকৃত)."""
    if p.isascii():
        return re.compile(r"\b" + re.escape(p.lower()) + r"\b")
    return re.compile(re.escape(p))


_BLOCK_RES = [_block_pattern(p) for p in BLOCK_PATTERNS]


def blocked(title):
    """Cheap title-level rejection before any network or API cost."""
    low = title.lower()
    return any(r.search(low) for r in _BLOCK_RES)


_NORM_RE = re.compile(r"[\W_]+", re.UNICODE)


def pool_id(title, paper):
    """One pool row per (headline, paper). Keyed on the TEXT, not the URL,
    because the same article arrives both as a Google News redirect and as the
    paper's own link — two URLs, one headline."""
    key = _NORM_RE.sub("", (title or "").lower()) + "|" + (paper or "").lower()
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def strip_publisher(title, publisher):
    """Google News titles end in " - <Publisher>"; drop it."""
    if publisher and title.endswith(" - " + publisher):
        return title[: -len(publisher) - 3].strip()
    m = re.match(r"^(.*\S)\s+-\s+[^-]{2,60}$", title)
    return m.group(1) if (m and not publisher) else title


def is_gnews(url):
    return "news.google.com" in (url or "")


def now_ts():
    return time.time()


def _int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


# ----------------------------------------------------------------------------
# Gemini session: key rotation, model fall-through, request budget
# ----------------------------------------------------------------------------
class Gemini:
    """One Gemini 'session' for a run. `call()` returns parsed JSON or None and
    never raises for quota trouble — it rotates keys/models itself and sets
    `stopped` when nothing can serve requests any more."""

    def __init__(self):
        self.stats = GeminiStats()
        self.key_index = -1
        self.client = None
        self.model = None
        self.dead_models = set()
        self.stopped = False
        if not self._rotate_key():
            log.error("No usable Gemini model on any of the %d key(s).", len(API_KEYS))
            self.stopped = True

    def _rotate_key(self):
        while self.key_index + 1 < len(API_KEYS):
            self.key_index += 1
            name, key = API_KEYS[self.key_index]
            self.client = genai.Client(api_key=key)
            self.dead_models = set()
            self.stats.reset_backoff()
            self.model = pick_model(self.client, override=GEMINI_MODEL)
            if self.model:
                log.info("Gemini key %s, model %s", name, self.model)
                return True
            log.error("No usable Gemini model for key %s; trying the next.", name)
        return False

    @property
    def key_name(self):
        return API_KEYS[self.key_index][0] if 0 <= self.key_index < len(API_KEYS) else "-"

    def call(self, prompt, temperature=0.2):
        if self.stopped:
            return None
        if self.stats.requests >= MAX_GEMINI_CALLS:
            log.info("Reached UPDATES_MAX_GEMINI_CALLS=%d; no more Gemini calls this run.",
                     MAX_GEMINI_CALLS)
            self.stopped = True
            return None
        while True:
            try:
                data = generate_json(self.client, self.model, prompt,
                                     temperature=temperature, stats=self.stats)
                time.sleep(GEMINI_COOLDOWN_SECONDS)
                return data
            except ModelUnavailable:
                self.dead_models.add(self.model)
                self.model = pick_model(self.client, exclude=self.dead_models,
                                        override=GEMINI_MODEL)
                if self.model:
                    log.info("Switched to Gemini model: %s", self.model)
                    continue
                log.error("Ran out of usable models on key %s.", self.key_name)
            except DailyQuotaExhausted:
                log.warning("Daily quota exhausted on key %s.", self.key_name)
            except QuotaBlocked as exc:
                log.error("Gemini key %s is blocked: %s", self.key_name, exc)
            if not self._rotate_key():
                log.error("No Gemini key can serve requests — stopping Gemini work.")
                self.stopped = True
                return None


# ----------------------------------------------------------------------------
# Collection
# ----------------------------------------------------------------------------
GNEWS_GAP_SECONDS = 2.0       # between Google News requests
GNEWS_429_WAITS = (30, 90)    # back-off before each retry of a 429
_last_gnews = [0.0]


def _gnews_fetch(url):
    """Google News, politely. A run makes ~50 searches; fired back to back they
    drew "429 Too Many Requests" in a live test (2026-11-30), losing those
    searches for the run. So requests are spaced, and a 429 is waited out and
    retried before the search is given up."""
    import requests
    for attempt in range(len(GNEWS_429_WAITS) + 1):
        wait = GNEWS_GAP_SECONDS - (time.time() - _last_gnews[0])
        if wait > 0:
            time.sleep(wait)
        _last_gnews[0] = time.time()
        try:
            return fetch_feed(url)
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status != 429 or attempt == len(GNEWS_429_WAITS):
                raise
            log.warning("Google News 429; waiting %ds before retrying.", GNEWS_429_WAITS[attempt])
            time.sleep(GNEWS_429_WAITS[attempt])


def _gnews_items(query, lang, window):
    """(link, title, publisher) for a Google News search."""
    parsed = _gnews_fetch(gnews_search_url(query, lang=lang, window=window))
    out = []
    for e in parsed.entries:
        src = e.get("source") or {}
        publisher = plain_text(src.get("title", "") if hasattr(src, "get") else "")
        title = strip_publisher(plain_text(e.get("title", "")), publisher)
        if title and e.get("link"):
            out.append((e.get("link"), title, publisher or "Google News"))
    return out


def _feed_items(url):
    """(link, title) for a paper's own feed, skipping stale items."""
    parsed = fetch_feed(url)
    out = []
    for e in parsed.entries:
        age = entry_age_hours(e)
        if age is not None and age > FEED_MAX_AGE_HOURS:
            continue
        title = plain_text(e.get("title", ""))
        if title and e.get("link"):
            out.append((e.get("link"), title))
    return out


def collect_candidates():
    """Every headline the sources offer right now, de-duplicated and with
    blocked titles removed. `priority` orders triage when the run's budget
    cannot cover everything: question-shaped searches first (their results are
    already exam-shaped), then wire feeds, then whole-paper coverage."""
    cands = {}
    n_blocked = 0

    def add(url, title, paper, lang, hint, priority, intl=False):
        nonlocal n_blocked
        if blocked(title):
            n_blocked += 1
            return
        pid = pool_id(title, paper)
        if pid in cands:
            return
        cands[pid] = {"id": pid, "url": url, "title": title[:300], "paper": paper,
                      "lang": lang, "hint": hint, "priority": priority, "intl": bool(intl)}

    for q in EXAM_QUERIES:
        try:
            items = _gnews_items(q["query"], q["lang"], SEARCH_WINDOW)
        except Exception as exc:
            log.warning("Query failed [%s]: %s", q["name"], exc)
            continue
        for link, title, publisher in items:
            add(link, title, publisher, q["lang"], q["category"], 0,
                intl=q["category"] == "international")
        log.info("Query [%s]: %d", q["name"], len(items))

    for f in NEWS_FEEDS:
        try:
            items = _feed_items(f["url"])
        except Exception as exc:
            log.warning("Feed failed [%s]: %s", f["name"], exc)
            continue
        for link, title in items:
            add(link, title, f["name"], f["lang"], f["category"], 1,
                intl=f["category"] == "international")
        log.info("Feed [%s]: %d", f["name"], len(items))

    for p in PAPER_SEARCHES:
        query = f"site:{p['domain']} {PAPER_FACT_TERMS[p['lang']]}"
        try:
            items = _gnews_items(query, p["lang"], PAPER_SEARCH_WINDOW)
        except Exception as exc:
            log.warning("Paper search failed [%s]: %s", p["paper"], exc)
            continue
        # The paper is known from the query; Google's publisher label varies
        # ("SAMAKAL", "সমকাল"), and one spelling keeps the sources list clean.
        for link, title, _publisher in items:
            add(link, title, p["paper"], p["lang"], "", 2, intl=p.get("intl"))
        log.info("Paper search [%s]: %d", p["paper"], len(items))

    for f in PAPER_FEEDS:
        try:
            items = _feed_items(f["url"])
        except Exception as exc:
            log.warning("Paper feed failed [%s]: %s", f["url"], exc)
            continue
        for link, title in items:
            add(link, title, f["paper"], f["lang"], "", 2, intl=f.get("intl"))
        log.info("Paper feed [%s]: %d", f["url"], len(items))

    log.info("Candidates: %d unique, %d blocked by title", len(cands), n_blocked)
    return list(cands.values())


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _where(col, field, op, value):
    """Firestore filter that works on both old and new client versions."""
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return col.where(filter=FieldFilter(field, op, value))
    except ImportError:
        return col.where(field, op, value)


# ---- the headline pool --------------------------------------------------------
# Stored as a few LARGE documents per run, never one per headline. A run sees
# ~1,500-4,000 headlines; one document each would cost that many writes, plus a
# read each for de-duplication, every run — tens of thousands a day against a
# Firestore free tier (20k writes, 50k reads a day) the whole app shares. As
# batches it is a handful of writes and a few dozen reads per run.
#   {kind: "batch", seenAt, day, rows: [{id, url, title, paper, …}]}  per collect
#   {kind: "done",  seenAt, ids: [...]}                    per process run
POOL_ROWS_PER_DOC = 700      # ~0.5 MB a document, well under Firestore's 1 MiB
POOL_IDS_PER_DOC = 20000


def load_pool(db, since_ts):
    """(rows, done_ids) from pool documents newer than `since_ts`."""
    rows, done = [], set()
    for snap in _where(db.collection(POOL), "seenAt", ">=", since_ts).stream():
        d = snap.to_dict() or {}
        if d.get("kind") == "done":
            done.update(d.get("ids") or [])
        elif d.get("kind") == "batch":
            for r in d.get("rows") or []:
                rows.append({**r, "seenAt": d.get("seenAt") or 0})
    return rows, done


def file_new_candidates(db, cands):
    """File headlines not seen in the last POOL_TTL_DAYS. Returns how many."""
    seen_rows, _done = load_pool(db, now_ts() - POOL_TTL_DAYS * 86400)
    seen = {r.get("id") for r in seen_rows}
    new = [c for c in cands if c["id"] not in seen]
    stamp = now_ts()
    pool = db.collection(POOL)
    for k, chunk in enumerate(_chunks(new, POOL_ROWS_PER_DOC)):
        pool.document(f"b-{int(stamp)}-{k}").set({
            "kind": "batch", "seenAt": stamp, "day": today_bst(),
            "rows": [{key: c[key] for key in ("id", "url", "title", "paper", "lang",
                                              "hint", "priority", "intl")} for c in chunk],
            "createdAt": firestore.SERVER_TIMESTAMP,
        })
    log.info("Pool: %d new headline(s), %d already seen", len(new), len(cands) - len(new))
    return len(new)


def mark_done(db, ids):
    """Record headlines a process run has finished with."""
    ids = sorted(set(ids))
    stamp = now_ts()
    pool = db.collection(POOL)
    for k, chunk in enumerate(_chunks(ids, POOL_IDS_PER_DOC)):
        pool.document(f"d-{int(stamp)}-{k}").set({"kind": "done", "seenAt": stamp, "ids": chunk})


def run_collect(db):
    file_new_candidates(db, collect_candidates())


# ----------------------------------------------------------------------------
# Grouping and ranking — no Gemini
# ----------------------------------------------------------------------------
_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_EMBEDDER = [None]            # loaded once per run (~2 s), then reused


def embed_titles(titles):
    """Unit-length vectors for headlines (local model, no API). Bengali digits
    are mapped to Latin first, so "২৮ দিনে" and "28 days" share their number."""
    import numpy as np
    if _EMBEDDER[0] is None:
        from fastembed import TextEmbedding
        _EMBEDDER[0] = TextEmbedding(model_name=EMBED_MODEL, cache_dir=EMBED_CACHE)
    model = _EMBEDDER[0]
    vecs = np.array(list(model.embed([t.translate(_BN_DIGITS) for t in titles], batch_size=64)),
                    dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vecs / norms


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def group_rows(vecs, titles, langs, tau=GROUP_TAU, tau_en=GROUP_TAU_EN):
    """Average-linkage grouping of headlines into stories. Returns lists of
    row indices.

    A pair may link when its similarity clears the threshold, strongest pairs
    first, and two groups merge only if their AVERAGE similarity clears it too
    — so one loose pair cannot chain different stories together. Two guards,
    both from a test on 1,611 real headlines (2026-11-30):
      • English pairs need `tau_en` (0.85). The small model reads short English
        headlines by topic: at 0.70 it put fourteen different GDP stories
        (India's growth, a tax ratio, a health budget…) in one group.
      • Two headlines that both carry figures but share none are different
        events — "4.60%" and "7.9%" never describe the same release.
    """
    import numpy as np
    n = len(vecs)
    if n == 0:
        return []
    nums = [set(_NUMBER.findall(t.translate(_BN_DIGITS))) for t in titles]
    english = [lang == "en" for lang in langs]
    sim = vecs @ vecs.T
    np.fill_diagonal(sim, -1.0)
    a_idx, b_idx = np.nonzero(np.triu(sim, 1) >= min(tau, tau_en))
    order = np.argsort(-sim[a_idx, b_idx], kind="stable")
    owner = list(range(n))
    groups = {i: [i] for i in range(n)}
    for k in order:
        x, y = int(a_idx[k]), int(b_idx[k])
        if english[x] and english[y] and sim[x, y] < tau_en:
            continue
        if nums[x] and nums[y] and not (nums[x] & nums[y]):
            continue
        gx, gy = owner[x], owner[y]
        if gx == gy:
            continue
        A, B = groups[gx], groups[gy]
        bar = tau_en if all(english[i] for i in A + B) else tau
        if sim[np.ix_(A, B)].mean() < bar:
            continue
        for z in B:
            owner[z] = gx
        A.extend(B)
        del groups[gy]
    return list(groups.values())


_FACT_WORDS = re.compile(
    "নিযুক্ত|নিয়োগ পেলেন|শপথ|সূচক|র‍্যাংকিং|চুক্তি|সমঝোতা|উদ্বোধন|পুরস্কার|পদক|"
    "রিজার্ভ|রেমিট্যান্স|প্রবাসী আয়|মূল্যস্ফীতি|জিডিপি|প্রবৃদ্ধি|অধ্যাদেশ|আইন পাস|সম্মেলন|"
    "নির্বাচিত|চ্যাম্পিয়ন|রেকর্ড|প্রথম|মহাপরিচালক|চেয়ারম্যান|গভর্নর|উপাচার্য|রাষ্ট্রদূত|"
    "দিবস|প্রতিপাদ্য|বাজেট|সমীক্ষা|জরিপ|শুমারি|পাসের হার|মহড়া|যুদ্ধবিরতি|সদস্যপদ|"
    "নির্বাচনে জয়ী|দ্রুততম|চালু|শিরোপা|ভূমিকম্প|"
    r"appointed|sworn|index|rank|agreement|\bMoU\b|treaty|inaugurat|award|prize|reserve|"
    r"remittance|inflation|\bGDP\b|ordinance|summit|elected|champion|record|first|chief|"
    r"governor|ambassador|UNESCO|launched|theme|budget|survey|census|ceasefire|truce|"
    r"exercise|joins|member|Grand Slam|Wimbledon|US Open|French Open|Australian Open|"
    r"Ballon|Champions League|magnitude|festival|\bWHO\b|certif", re.I)
_DIGIT = re.compile("[0-9০-৯]")


def unit_rank(rows):
    """Free importance score for one grouped story. Coverage dominates — an
    event eight papers carried outranks a one-paper item — then fact-shaped
    words, a figure, and whether a question-shaped search found it. A story
    whose every headline is a question ("কী পেল বাংলাদেশ?") is usually
    analysis, so it sinks."""
    import math
    titles = [r.get("title", "") for r in rows]
    papers = len({r.get("paper") for r in rows})
    fact = max((len(_FACT_WORDS.findall(t)) for t in titles), default=0)
    score = 1.5 * math.log2(1 + papers) + min(fact, 3)
    score += 0.5 if any(_DIGIT.search(t) for t in titles) else 0
    score += 1.0 if any(r.get("priority") == 0 for r in rows) else 0
    score -= 2.0 if titles and all(t.strip().endswith("?") for t in titles) else 0
    return score


def build_units(rows):
    """Group rows into stories and rank them, best first:
    [{rows, rank, papers}]."""
    if not rows:
        return []
    titles = [r.get("title", "") for r in rows]
    groups = group_rows(embed_titles(titles), titles, [r.get("lang", "") for r in rows])
    units = []
    for g in groups:
        members = [rows[i] for i in g]
        units.append({"rows": members, "rank": unit_rank(members),
                      "papers": len({r.get("paper") for r in members})})
    units.sort(key=lambda u: u["rank"], reverse=True)
    return units


def _is_intl(u):
    return any(r.get("intl") for r in u["rows"])


def choose_offer(units, size=EVENT_CANDIDATES, reserve=INTL_RESERVE):
    """The stories the event call sees: the best by free rank, but with
    `reserve` places kept for international stories. Coverage drives the rank,
    and a world event that only the wire agencies and foreign desks carried
    would otherwise lose every place to stories eight Bangladeshi papers ran."""
    head = units[:size - reserve]
    rest = units[size - reserve:]
    intl = [u for u in rest if _is_intl(u)][:reserve]
    taken = {id(u) for u in head + intl}
    fill = [u for u in rest if id(u) not in taken][:size - len(head) - len(intl)]
    return sorted(head + intl + fill, key=lambda u: u["rank"], reverse=True)


def _unit_line(i, u):
    """One prompt line per story: coverage, best headline, one other wording."""
    rows = sorted(u["rows"], key=lambda r: r.get("priority", 9))
    first = rows[0]
    line = f"{i}. ({u['papers']} papers) [{first.get('paper', '')}] {first.get('title', '')}"
    other = next((r for r in rows[1:] if r.get("title") != first.get("title")), None)
    if other:
        line += f" || [{other.get('paper', '')}] {other.get('title', '')}"
    return line


# ----------------------------------------------------------------------------
# Processing: events → read → write
# ----------------------------------------------------------------------------
def recent_updates(col, days=3):
    """Updates of the last few days, drafts included: [{id, title, date, status}]."""
    since = (dt.date.fromisoformat(today_bst()) - dt.timedelta(days=days)).isoformat()
    try:
        out = []
        for s in _where(col, "date", ">=", since).stream():
            d = s.to_dict() or {}
            if d.get("title"):
                out.append({"id": s.id, "title": d["title"], "date": d.get("date", ""),
                            "status": d.get("status", "published")})
        return out
    except Exception as exc:
        log.warning("Could not read recent updates (continuing): %s", exc)
        return []


class DuplicateCheck:
    """Flags a new note whose headline is close to one already written in the
    last few days — or earlier in this run. A flag, never a drop: the admin
    decides. The event call already drops repeats with no new fact, so this
    catches what that judgement misses.

    Compares the notes' own Bengali headlines with the grouping model.
    Measured on 2026-11-30's real Bangla headlines: at 0.70 (with the figures
    guard) it caught 85% of same-event pairs, while about 1 note in 100 would
    be flagged wrongly against 45 recent headlines."""

    def __init__(self, recent):
        self.items = list(recent)
        self.vecs = embed_titles([r["title"] for r in self.items]) if self.items else None

    def check(self, title):
        """Up to two likely duplicates of `title`, closest first."""
        vec = embed_titles([title])
        found = []
        if self.vecs is not None and len(self.items):
            sims = (self.vecs @ vec[0]).tolist()
            nums = set(_NUMBER.findall(title.translate(_BN_DIGITS)))
            for item, sim in zip(self.items, sims):
                theirs = set(_NUMBER.findall(item["title"].translate(_BN_DIGITS)))
                if sim >= DUP_TAU and not (nums and theirs and not (nums & theirs)):
                    found.append({**item, "similarity": round(float(sim), 2)})
            found.sort(key=lambda d: d["similarity"], reverse=True)
        return found[:2], vec

    def add(self, item, vec):
        """Remember a note written in this run, so its twin later on is flagged."""
        import numpy as np
        self.items.append(item)
        self.vecs = vec if self.vecs is None else np.vstack([self.vecs, vec])


def pick_events(gem, units, recent):
    """The one ranking call: [{members, score, category, topic}] best first,
    repeats and low scores dropped. None when the call failed."""
    lines = "\n".join(_unit_line(i, u) for i, u in enumerate(units))
    data = gem.call(EVENTS_PROMPT
                    .replace("{min}", str(EVENT_MIN))
                    .replace("{recent}", "\n".join(f"- {t}" for t in recent if t) or "(none)")
                    .replace("{lines}", lines), temperature=0.1)
    if not isinstance(data, dict):
        return None
    used, out = set(), []
    for c in data.get("events") or []:
        if not isinstance(c, dict) or c.get("repeat") is True:
            continue
        ids = []
        for i in c.get("ids") or []:
            i = _int(i)
            if i is not None and 0 <= i < len(units) and i not in used:
                used.add(i)
                ids.append(i)
        if not ids:
            continue
        members = [r for i in ids for r in units[i]["rows"]]
        cat = str(c.get("category", "")).strip().lower()
        out.append({
            "members": members,
            "score": _int(c.get("score"), 0),
            "category": cat if cat in CATEGORIES else (members[0].get("hint") or ""),
            "topic": plain_text(str(c.get("topic", "")))[:120],
        })
    # Best first; among equals, the event more papers carried.
    out.sort(key=lambda c: (c["score"], len({m.get("paper") for m in c["members"]})),
             reverse=True)
    return out


def read_members(members):
    """Fetch up to MAX_READ member articles, one per paper, direct links first.
    Returns [{n, paper, url, title, text}] numbered 1..k."""
    order = sorted(members, key=lambda m: (is_gnews(m.get("url")), m.get("priority", 9)))
    read, papers = [], set()
    for m in order:
        if len(read) >= MAX_READ:
            break
        if m.get("paper") in papers:
            continue
        url = m.get("url", "")
        if is_gnews(url):
            url = resolve_gnews_link(url)
            if not url:
                continue
            m["url"] = url          # cite the article, not the redirect
        text, _author, _meta_title = extract_article(url)
        if len(text) < MIN_ARTICLE_CHARS or looks_mojibake(text):
            log.info("Unreadable, trying another member: %s", url[:90])
            continue
        papers.add(m.get("paper"))
        read.append({"n": len(read) + 1, "paper": m.get("paper", ""), "url": url,
                     "title": m.get("title", ""), "text": text[:ARTICLE_CHARS]})
    return read


def _norm(s):
    return _NORM_RE.sub("", (s or "").lower())


def clean_note(data, n_read, fallback_category):
    """Validate the model's note. None when it is unusable.

    Facts must cite articles that were actually read; MCQs must have four
    distinct options, an in-range answer, and rest on a fact that survived —
    an MCQ whose fact was dropped would test something no longer on the page.
    """
    if not isinstance(data, dict):
        return None
    title = plain_text(str(data.get("title", "")))[:200]

    facts, index_map = [], {}
    for i, f in enumerate(data.get("facts") or []):
        if not isinstance(f, dict):
            continue
        text = plain_text(str(f.get("text", "")))
        refs = sorted({r for r in (_int(x) for x in (f.get("refs") or []))
                       if r is not None and 1 <= r <= n_read})
        if len(text) < 10 or not refs or len(facts) >= 7:
            continue
        index_map[i] = len(facts)
        facts.append({"text": text, "refs": refs})
    if not title or len(facts) < 2 or not has_concrete_fact([f["text"] for f in facts]):
        return None

    mcqs = []
    for m in data.get("mcqs") or []:
        if not isinstance(m, dict) or len(mcqs) >= 3:
            continue
        q = plain_text(str(m.get("question", "")))
        opts = [plain_text(str(o)) for o in (m.get("options") or [])]
        ans, fact = _int(m.get("answer")), _int(m.get("fact"))
        if (len(q) < 10 or len(opts) != 4 or not all(opts)
                or len({_norm(o) for o in opts}) != 4
                or ans is None or not (0 <= ans < 4)
                or fact not in index_map):
            continue
        mcqs.append({"question": q, "options": opts, "answer": ans,
                     "fact": index_map[fact]})

    category = str(data.get("category", "")).strip().lower()
    ntype = str(data.get("type", "")).strip().lower()
    as_list = lambda key, cap: [t for t in (plain_text(str(x)) for x in (data.get(key) or []))
                                if len(t) > 10][:cap]
    return {
        "title": title,
        "category": category if category in CATEGORIES else fallback_category,
        "type": ntype if ntype in NOTE_TYPES else "other",
        "facts": facts,
        "remember": as_list("remember", 2),
        "conflicts": as_list("conflicts", 3),
        "mcqs": mcqs,
    }


def write_notes(gem, batch):
    """Write the notes for up to NOTES_PER_CALL events in ONE Gemini call.

    The free tier's binding limit is requests per day, not tokens, so three
    events in one request cost a third of three separate ones. Returns one
    (status, note, read) per event, in order:
      "written"    note is usable
      "unusable"   the model's note failed validation
      "unreadable" no member article could be fetched
      "pending"    the call did not happen or failed — try again next run
    """
    results = [None] * len(batch)
    readable = []                                   # (index in batch, read)
    for i, cl in enumerate(batch):
        read = read_members(cl["members"])
        if read:
            readable.append((i, read))
        else:
            log.info("No readable article for [%s] — skipped.", cl["topic"])
            results[i] = ("unreadable", None, None)
    if not readable:
        return results

    sections = []
    for k, (_i, read) in enumerate(readable, 1):
        articles = "\n\n".join(f"[{a['n']}] {a['paper']} — {a['title']}\n{a['text']}" for a in read)
        sections.append(f"===== EVENT {k} =====\n{articles}")
    data = gem.call(NOTE_PROMPT.replace("{k}", str(len(readable)))
                    .replace("{events}", "\n\n".join(sections)), temperature=0.2)

    if not isinstance(data, dict):
        for i, _read in readable:
            results[i] = ("pending", None, None)
        return results
    by_event = {}
    for entry in data.get("notes") or []:
        if isinstance(entry, dict):
            k = _int(entry.get("event"))
            if k is not None and k not in by_event:
                by_event[k] = entry
    for k, (i, read) in enumerate(readable, 1):
        note = clean_note(by_event.get(k), len(read), batch[i]["category"] or "bangladesh")
        results[i] = ("written", note, read) if note else ("unusable", None, read)
    return results


def save_note(db, col, cl, note, read, similar=()):
    read_papers = {a["paper"] for a in read}
    also, seen = [], set()
    for m in cl["members"]:
        p = m.get("paper", "")
        if p in read_papers or p in seen:
            continue
        seen.add(p)
        also.append({"paper": p, "url": m.get("url", ""), "title": m.get("title", "")})
    doc_id = hashlib.sha1("|".join(sorted(str(m.get("id")) for m in cl["members"]))
                          .encode("utf-8")).hexdigest()[:20]
    fields = period_fields(today_bst())
    col.document(doc_id).set({
        "title": note["title"],
        "category": note["category"],
        "type": note["type"],
        "facts": note["facts"],
        # Plain fact texts — what the older app screens and the admin editor read.
        "points": [f["text"] for f in note["facts"]],
        "remember": note["remember"],
        "conflicts": note["conflicts"],
        "mcqs": note["mcqs"],
        "sources": [{"n": a["n"], "paper": a["paper"], "url": a["url"], "title": a["title"]}
                    for a in read],
        "alsoReported": also[:10],
        # Notes from the last few days whose headline is close to this one —
        # shown to the reviewer, who decides (DuplicateCheck).
        "possibleDuplicates": [{k: d[k] for k in ("id", "title", "date", "status", "similarity")}
                               for d in similar],
        "source": read[0]["paper"],
        "sourceUrl": read[0]["url"],
        "score": cl["score"],
        "pipeline": "aggregator-1",
        # Drafts are invisible to students until an admin publishes them.
        "status": "published" if AUTO_PUBLISH else "draft",
        **fields,
        "publishedAt": firestore.SERVER_TIMESTAMP,
        "createdAt": firestore.SERVER_TIMESTAMP,
    })
    touch_archive_index(db, fields)
    return doc_id


def run_process(db, gem):
    run_collect(db)

    col = db.collection("updates")
    purge_expired(db, col)
    purge_pool(db)

    pool_rows, done = load_pool(db, now_ts() - LOOKBACK_HOURS * 3600)
    rows = [r for r in pool_rows if r.get("id") not in done]
    log.info("Process: %d unprocessed headline(s)", len(rows))
    if not rows:
        return 0, 0
    if gem.stopped:
        return 0, 1

    units = build_units(rows)
    offered = choose_offer(units)
    log.info("Grouped into %d stories (%d carried by 2+ papers); offering %d (%d international)",
             len(units), sum(u["papers"] > 1 for u in units), len(offered),
             sum(_is_intl(u) for u in offered))

    recent = recent_updates(col)
    clusters = pick_events(gem, offered, [r["title"] for r in recent])
    if clusters is None:
        log.error("Event call failed; headlines stay unprocessed for the next run.")
        return 0, 1
    log.info("Events judged %d+: %d", EVENT_MIN, len(clusters))

    # Every event that clears the bar is written — no daily quota of events.
    # MAX_ITEMS is only a runaway guard, far above a normal day.
    worthy = [cl for cl in clusters if cl["score"] >= MIN_SCORE]
    if len(worthy) > MAX_ITEMS:
        log.warning("%d events cleared the bar; writing %d now, the rest next run.",
                    len(worthy), MAX_ITEMS)
    todo = worthy[:MAX_ITEMS]

    dupes = DuplicateCheck(recent) if todo else None
    saved = failed = consecutive = 0
    carried = []                       # events left for the next run
    for start in range(0, len(todo), NOTES_PER_CALL):
        batch = todo[start:start + NOTES_PER_CALL]
        if gem.stopped or consecutive >= MAX_CONSECUTIVE_FAILURES:
            carried.extend(batch)
            continue
        for cl, (status, note, read) in zip(batch, write_notes(gem, batch)):
            if status == "pending":
                carried.append(cl)
            elif status == "unusable":
                failed += 1
                consecutive += 1
                log.info("Note unusable for [%s]", cl["topic"])
            elif status == "written":
                consecutive = 0
                similar, vec = dupes.check(note["title"])
                doc_id = save_note(db, col, cl, note, read, similar)
                dupes.add({"id": doc_id, "title": note["title"], "date": today_bst(),
                           "status": "published" if AUTO_PUBLISH else "draft"}, vec)
                saved += 1
                log.info("Saved %s (score %d, %d source(s), %d MCQ%s) [%s] %s", doc_id,
                         cl["score"], len(read), len(note["mcqs"]),
                         f", POSSIBLE DUPLICATE of {similar[0]['id']}" if similar else "",
                         note["category"], note["title"][:70])
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            log.error("%d notes in a row unusable; leaving the rest for the next run.",
                      consecutive)
    carried.extend(worthy[MAX_ITEMS:])

    # Everything the event call saw is done with — written, judged too weak, a
    # repeat, or unreadable — EXCEPT events that deserved a note and did not get
    # one (quota, a failed call, the runaway guard): those stay unprocessed so
    # the next run writes them. Stories ranked below the offer cut also stay,
    # and one that more papers pick up by then rises and gets its turn.
    keep = {r.get("id") for cl in carried for r in cl["members"]}
    mark_done(db, [r.get("id") for u in offered for r in u["rows"] if r.get("id") not in keep])
    if carried:
        log.info("%d event(s) carried over to the next run.", len(carried))
    return saved, failed


# ----------------------------------------------------------------------------
# Archive index, retention
# ----------------------------------------------------------------------------
RETENTION_DAYS = 365


def touch_archive_index(db, fields):
    """Record this item's month and week in the archive index."""
    try:
        db.collection("updates_meta").document("index").set({
            "months": firestore.ArrayUnion([fields["month"]]),
            "weeks": firestore.ArrayUnion([fields["weekStart"]]),
        }, merge=True)
    except Exception as exc:
        log.warning("Archive index update failed (continuing): %s", exc)


def purge_pool(db):
    """Pool rows only exist to de-duplicate; a few days covers every overlap."""
    cutoff = now_ts() - POOL_TTL_DAYS * 86400
    try:
        old = list(_where(db.collection(POOL), "seenAt", "<", cutoff).stream())
    except Exception as exc:
        log.warning("Pool purge query failed (continuing): %s", exc)
        return
    for chunk in _chunks(old, 400):
        batch = db.batch()
        for snap in chunk:
            batch.delete(snap.reference)
        batch.commit()
    if old:
        log.info("Pool: purged %d row(s) older than %d days", len(old), POOL_TTL_DAYS)


def purge_expired(db, col):
    """Drop items older than a year, and prune the index to match.

    A year is the useful horizon: a candidate preparing for an exam revises the
    last twelve months of current affairs, and anything older belongs in the
    static syllabus rather than a news feed.
    """
    cutoff = (dt.date.fromisoformat(today_bst()) - dt.timedelta(days=RETENTION_DAYS)).isoformat()
    try:
        old = list(_where(col, "date", "<", cutoff).stream())
    except Exception as exc:
        log.warning("Retention query failed (continuing): %s", exc)
        return

    for chunk in _chunks(old, 400):
        batch = db.batch()
        for snap in chunk:
            batch.delete(snap.reference)
        batch.commit()
    if old:
        log.info("Purged %d update(s) older than %d days", len(old), RETENTION_DAYS)

    try:
        ref = db.collection("updates_meta").document("index")
        snap = ref.get()
        if not snap.exists:
            return
        data = snap.to_dict() or {}
        months = sorted(m for m in (data.get("months") or []) if m >= cutoff[:7])
        weeks = sorted(w for w in (data.get("weeks") or []) if w >= cutoff)
        if months != sorted(data.get("months") or []) or weeks != sorted(data.get("weeks") or []):
            ref.set({"months": months, "weeks": weeks}, merge=True)
    except Exception as exc:
        log.warning("Index prune failed (continuing): %s", exc)


# ----------------------------------------------------------------------------
def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else "process").strip().lower()
    if mode not in ("collect", "process"):
        log.error("Usage: python updates.py collect|process")
        sys.exit(2)

    db = init_firebase()

    # Collecting needs no Gemini at all — not even a key.
    if mode == "collect":
        run_collect(db)
        log.info("Collect done.")
        return

    if not API_KEYS:
        log.error("No Gemini key. Set UPDATES_GEMINI_API_KEY (preferred) or GEMINI_API_KEY.")
        sys.exit(1)
    if not OWN_KEY:
        log.warning("Using the shared GEMINI_API_KEY — this competes with the editorial "
                    "pipeline's quota. Add UPDATES_GEMINI_API_KEY from a SEPARATE project.")
    gem = Gemini()

    saved, failed = run_process(db, gem)
    log.info("Process done. saved=%d failed=%d gemini_requests=%d key=%s status=%s",
             saved, failed, gem.stats.requests, gem.key_name,
             "published" if AUTO_PUBLISH else "draft")
    if saved == 0 and (failed > 0 or gem.stopped):
        log.error("FAILED: no notes saved. Last Gemini error: %s",
                  (gem.stats.last_error or "n/a")[:300])
        sys.exit(1)


if __name__ == "__main__":
    main()
