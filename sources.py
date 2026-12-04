"""
Feed configuration for the daily editorial pipeline.

Three feed types:
  - "rss"   : a direct RSS/Atom feed URL.
  - "gnews" : sources with no usable feed. Google News RSS scoped to the paper's
              OPINION-SECTION PATH (site:prothomalo.com/opinion when:1d), with
              redirect links decoded by `googlenewsdecoder` (needs selectolax
              0.4.x — see requirements.txt). If decoding fails for an item,
              that item is skipped, never the whole run.
  - "html"  : section pages scraped for article links (New Age).
  - "quintype": the paper's own search API by section id (Prothom Alo);
              see main.fetch_quintype.

`origin` ("national" | "international") drives the app's paper toggle.

EDITORIAL-ONLY GATEKEEPING. Until 2026-11-30 a Gemini call per article judged
"opinion or hard news?"; that call is gone (the pipeline makes no per-article
model calls at all — see main.py), so the gate is now the SOURCE itself: every
feed below is an opinion section, a path-scoped query into one, or a path
filter (Al Jazeera /opinions/). main.py also drops section index pages
(prothomalo.com/opinion itself) by URL shape.
"""

# Default opinion-section search terms for Google News queries.
GNEWS_OPINION_TERMS = {
    "bn": '(মতামত OR সম্পাদকীয় OR "উপ-সম্পাদকীয়" OR কলাম OR বিশ্লেষণ)',
    "en": "(opinion OR editorial OR op-ed OR column OR analysis OR commentary)",
}

FEEDS = [
    # Since 2026-11-30 no model judges each article, so a source belongs here
    # only if what it returns is opinion by construction — an opinion-section
    # feed, or a Google News query scoped to an opinion-section PATH. Mixed news
    # sources (Ittefaq, Jugantor, AP, Reuters, WEF, Down To Earth, SciDev) were
    # dropped: without the old Gemini gate they would let hard news through,
    # and most of them refused to be read anyway (403/401 on 2026-11-30).
    # `kind` is the article type shown in the app when the URL does not say.

    # ---------------- Bangladeshi sources ----------------
    # Daily Star, Dhaka Tribune and FE from their own opinion pages (2026-12-05).
    # Same day, same check: the Daily Star RSS listed 7 pieces, its page 38
    # (editorials, views, The Third View, interviews); Dhaka Tribune's Google
    # News query found 1, its page 19; FE's query found 0, its editorial page 4.
    # Section pages also list older pieces — main.too_old drops those by the
    # page's own date.
    {"name": "The Daily Star", "type": "html", "lang": "en", "origin": "national",
     "page": "https://www.thedailystar.net/opinion",
     "link_pattern": r"/opinion/(?:views|editorial|interviews|op-ed|columns|analysis)[^\"'\s<>]*/news/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "op-ed"},
    # Prothom Alo: straight from the site's own (Quintype) search API, not Google
    # News. Checked 2026-12-05 against a reader's PDF of that day's print pages:
    # Google News carried ~9 of Prothom Alo's opinion pieces a day and missed print
    # columns; the API returned all 18 of 3-4 December, each with its section
    # (editorial/column/...) and edition (print/online). Letters and memoirs left out.
    {"name": "Prothom Alo", "type": "quintype", "lang": "bn", "origin": "national",
     "base": "https://www.prothomalo.com",
     # 17690 মতামত, 17691 সম্পাদকীয়, 22329 কলাম, 17693 সাক্ষাৎকার, 22330 প্রতিক্রিয়া
     "section_ids": [17690, 17691, 22329, 17693, 22330],
     "max_items": 15,
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Samakal", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "samakal.com/opinion", "terms": "",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Naya Diganta", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "dailynayadiganta.com/opinions", "terms": "",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Amar Desh", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "dailyamardesh.com/op-ed", "terms": "",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "bdnews24", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "bangla.bdnews24.com/opinion", "terms": "",
     "default_category": "Public Policy", "kind": "op-ed"},
    # Added 2026-11-30 after a readability check of more papers' opinion
    # sections (Kalbela and Daily Sun were found but refuse to be read;
    # Desh Rupantor, Daily Observer and Manab Zamin's opinion pages do not
    # reach Google News).
    {"name": "Ajker Patrika", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "ajkerpatrika.com/op-ed", "terms": "",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "Bangla Tribune", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "banglatribune.com/columns", "terms": "",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Dhaka Tribune", "type": "html", "lang": "en", "origin": "national",
     "page": "https://www.dhakatribune.com/opinion",
     "link_pattern": r"/opinion/(?:op-ed|editorial|longform|special)/\d+/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "The Financial Express", "type": "html", "lang": "en", "origin": "national",
     "page": "https://today.thefinancialexpress.com.bd/editorial",
     "link_pattern": r"https://today\.thefinancialexpress\.com\.bd/(?:editorial|views-opinion|views-reviews)/[^\"'\s<>]+",
     "default_category": "Economy", "kind": "editorial",
     # Its pages carry no publication date (trafilatura guessed 2026-01-01 on
     # GitHub and dropped every piece as old); the "today" site is the current
     # print edition anyway, and dedupe keeps yesterday's pieces from repeating.
     "no_date_check": True},
    {"name": "Bangladesh Post", "type": "html", "lang": "en", "origin": "national",
     "page": "https://bangladeshpost.net/categories/opinion",
     "link_pattern": r"/posts/[a-z0-9-]*\d{4,}",
     # Newest first; the page lists weeks of pieces (all dropped as old) — the
     # top few are enough to catch a new one.
     "max_items": 6,
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "The Business Standard (Analysis)", "type": "rss", "lang": "en",
     "origin": "national", "url": "https://www.tbsnews.net/analysis/rss.xml",
     "default_category": "Economy", "kind": "analysis"},
    {"name": "The Business Standard (Thoughts)", "type": "rss", "lang": "en",
     "origin": "national", "url": "https://www.tbsnews.net/thoughts/rss.xml",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "TBS Bangla (মতামত)", "type": "rss", "lang": "bn", "origin": "national",
     "url": "https://www.tbsnews.net/bangla/opinion/rss.xml",
     # Its pubDate ("Sat, 11/28/2026 - 19:05") does not parse, so is_recent lets
     # every entry through; newest come first, so the top few are enough.
     "max_items": 6,
     "default_category": "Public Policy", "kind": "op-ed"},
    # Bonik Barta spreads opinion over three sections → custom multi-path query.
    {"name": "Bonik Barta", "type": "gnews", "lang": "bn", "origin": "national",
     "query": "site:bonikbarta.com/editorial OR site:bonikbarta.com/categories/opinion "
              "OR site:bonikbarta.com/categories/article",
     "default_category": "Economy", "kind": "column"},
    # Added 2026-12-05 from a reader's PDFs of the pieces that matter (4 days,
    # ~100 pages). Each opinion page is readable and lists only opinion; article
    # pages extracted to full text in a test run.
    {"name": "Ittefaq", "type": "html", "lang": "bn", "origin": "national",
     "page": "https://www.ittefaq.com.bd/opinion",
     "link_pattern": r"//www\.ittefaq\.com\.bd/\d{5,}/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Desh Rupantor", "type": "html", "lang": "bn", "origin": "national",
     "page": "https://www.deshrupantor.com/opinion",
     "link_pattern": r"//www\.deshrupantor\.com/\d{5,}/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Bangladesh Pratidin", "type": "html", "lang": "bn", "origin": "national",
     "page": "https://www.bd-pratidin.com/editorial",
     "link_pattern": r"https://www\.bd-pratidin\.com/(?:editorial|sub-editorial)/\d{4}/\d{2}/\d{2}/\d+",
     "default_category": "Public Policy", "kind": "column"},
    {"name": "Jagonews24", "type": "html", "lang": "bn", "origin": "national",
     "page": "https://www.jagonews24.com/opinion",
     "link_pattern": r"/opinion/article/\d{5,}",
     "default_category": "Public Policy", "kind": "column"},
    # Jugantor: left out (user, 2026-12-05). Its firewall answers 403 to every
    # automated article request, so it could only come in as title + link
    # (feed flag "link_only", still supported by main.py) — not worth it.
    # New Age: no RSS anywhere and Google News does not index newagebd.net →
    # scrape article links straight off the section pages.
    {"name": "New Age (Editorial)", "type": "html", "lang": "en", "origin": "national",
     "page": "https://www.newagebd.net/articlelist/25/editorial",
     "link_pattern": r"https://www\.newagebd\.net/post/editorial/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "editorial"},
    {"name": "New Age (Opinion)", "type": "html", "lang": "en", "origin": "national",
     "page": "https://www.newagebd.net/articlelist/54/Opinion",
     "link_pattern": r"https://www\.newagebd\.net/post/opinion/[^\"'\s<>]+",
     "default_category": "Public Policy", "kind": "op-ed"},

    # ---------------- International sources ----------------
    # No opinion-only feed exists; all.xml + path filter keeps only /opinions/.
    {"name": "Al Jazeera", "type": "rss", "lang": "en", "origin": "international",
     "url": "https://www.aljazeera.com/xml/rss/all.xml", "path_filter": "/opinions/",
     "default_category": "World Politics", "kind": "op-ed"},
    {"name": "Project Syndicate", "type": "rss", "lang": "en", "origin": "international",
     "url": "https://www.project-syndicate.org/rss",
     "default_category": "World Politics", "kind": "op-ed"},
    # Analysis outlets, verified readable 2026-11-30.
    {"name": "The Diplomat", "type": "rss", "lang": "en", "origin": "international",
     "url": "https://thediplomat.com/feed/",
     "default_category": "Geopolitics", "kind": "analysis"},
    {"name": "The Conversation", "type": "rss", "lang": "en", "origin": "international",
     "url": "https://theconversation.com/global/articles.atom",
     "default_category": "World Politics", "kind": "analysis"},
]

# Keyword → category matching (checked against feed-item title + summary).
# English keywords match on word boundaries (plural allowed); Bengali keywords
# match prefix-wise so inflected forms still hit. See main.py:_keyword_pattern.
TOPIC_KEYWORDS = {
    "Economy": [
        "economy", "economic", "inflation", "gdp", "remittance", "export",
        "import", "trade", "tariff", "budget", "tax", "banking", "imf",
        "world bank", "investment", "stock market", "reserve", "currency",
        "অর্থনীতি", "মূল্যস্ফীতি", "রেমিট্যান্স", "রপ্তানি", "আমদানি",
        "বাজেট", "ব্যাংক", "বিনিয়োগ", "রিজার্ভ", "শেয়ারবাজার",
        # not bare "কর": as a prefix it matched করা/করে/করতে, so nearly every
        # Bengali text scored Economy (found 2026-12-05).
        "করদাতা", "কর আদায়", "করহার", "করনীতি", "রাজস্ব",
    ],
    "World Politics": [
        "election", "diplomacy", "diplomatic", "united nations",
        "summit", "sanction", "foreign policy", "bilateral", "parliament",
        "president", "prime minister", "government", "democracy",
        "নির্বাচন", "কূটনীতি", "জাতিসংঘ", "নিষেধাজ্ঞা", "পররাষ্ট্র",
        "সংসদ", "রাষ্ট্রপতি", "প্রধানমন্ত্রী", "গণতন্ত্র", "রাজনীতি",
    ],
    "Geopolitics": [
        "geopolitics", "geopolitical", "geostrategic", "geoeconomic",
        "indo-pacific", "great power", "superpower", "regional power",
        "sphere of influence", "balance of power", "strategic rivalry",
        "proxy war", "hegemony",
        "ভূ-রাজনীতি", "ভূরাজনীতি", "ভূ-রাজনৈতিক", "ভূরাজনৈতিক",
        "পরাশক্তি", "আধিপত্য",
    ],
    "War & Peace": [
        "war", "conflict", "ceasefire", "military", "missile", "invasion",
        "peace talks", "armed", "troops", "refugee", "genocide", "nato",
        "যুদ্ধ", "সংঘাত", "যুদ্ধবিরতি", "সামরিক", "ক্ষেপণাস্ত্র",
        "শরণার্থী", "শান্তি আলোচনা", "সেনা",
    ],
    "Environment": [
        "climate", "environment", "pollution", "emission", "biodiversity",
        "flood", "cyclone", "drought", "renewable", "solar", "deforestation",
        "river", "ecosystem", "global warming", "carbon",
        "জলবায়ু", "পরিবেশ", "দূষণ", "বন্যা", "ঘূর্ণিঝড়", "খরা",
        "নবায়নযোগ্য", "নদী", "বন উজাড়", "কার্বন",
    ],
    "Agriculture": [
        "agriculture", "farmer", "crop", "harvest", "food security",
        "fertilizer", "irrigation", "paddy", "rice production", "wheat",
        "livestock", "fisheries", "seed", "agri",
        "কৃষি", "কৃষক", "ফসল", "ধানের", "আমন", "বোরো", "খাদ্য নিরাপত্তা",
        # "সার" and "গম" open everyday words (সারা দেশে, গমন); their forms instead.
        "সারের", "ইউরিয়া", "সেচ", "গমের", "মৎস্য", "বীজ",
    ],
    "Public Policy": [
        "policy", "reform", "education", "health care", "healthcare",
        "corruption", "governance", "infrastructure", "constitution",
        "judiciary", "civil service", "public administration", "subsidy",
        "নীতি", "সংস্কার", "শিক্ষা", "স্বাস্থ্য", "দুর্নীতি", "সুশাসন",
        "অবকাঠামো", "সংবিধান", "বিচার বিভাগ", "জনপ্রশাসন", "ভর্তুকি",
    ],
    "Art, Literature & Culture": [
        "art", "arts", "artist", "artwork", "painting", "sculpture",
        "literature", "literary", "novelist", "poet", "poetry", "fiction",
        "culture", "cultural", "heritage", "museum", "theatre", "theater",
        "folklore", "exhibition", "archaeology", "manuscript",
        "শিল্প-সাহিত্য", "শিল্পকলা", "সাহিত্য", "সংস্কৃতি", "সাংস্কৃতিক",
        "কবিতা", "কবি", "উপন্যাস", "ঐতিহ্য", "জাদুঘর", "চিত্রকলা",
        "নাটক", "প্রত্নতত্ত্ব",
    ],
}

# Religion and lifestyle: the app does not carry these (user, 2026-12-05 — only
# BCS-relevant analysis). main.off_topic weighs hits in the title and opening
# against the topic keywords above. Bengali keywords match as word prefixes, so
# words that open other words are avoided: ধর্ম (ধর্মঘট), নবী (নবীন), শিব (শিবির),
# ইসলাম (জামায়াতে ইসলামী — political).
OFF_TOPIC_KEYWORDS = [
    "কোরআন", "কুরআন", "হাদিস", "নামাজ", "রমজান", "রোজা", "তারাবি", "হজের", "হজ্জ",
    "ওমরাহ", "জাকাত", "ফজিলত", "সুন্নত", "মসজিদ", "আল্লাহ", "মহানবী", "নবীজি", "রাসুল",
    "জান্নাত", "ইসলামের", "শবে", "কোরবানি", "পূজা", "জন্মাষ্টমী", "শ্রীকৃষ্ণ", "দেবী",
    "দেবতা", "প্রার্থনা", "রেসিপি", "রান্না", "রূপচর্চা", "ফ্যাশন", "ত্বকের", "রাশিফল",
    "quran", "hadith", "ramadan", "hajj", "umrah", "zakat", "mosque", "puja",
    "recipe", "fashion", "skincare", "horoscope",
]
# Bylines that mark a religious column.
OFF_TOPIC_AUTHORS = ["মুফতি", "মুফতী", "মাওলানা", "হাফেজ"]
