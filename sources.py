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
    {"name": "The Daily Star", "type": "rss", "lang": "en", "origin": "national",
     "url": "https://www.thedailystar.net/opinion/rss.xml",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "Prothom Alo", "type": "gnews", "lang": "bn", "origin": "national",
     "domain": "prothomalo.com/opinion", "terms": "",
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
    {"name": "Dhaka Tribune", "type": "gnews", "lang": "en", "origin": "national",
     "domain": "dhakatribune.com/opinion", "terms": "",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "The Financial Express", "type": "gnews", "lang": "en", "origin": "national",
     "domain": "today.thefinancialexpress.com.bd/editorial", "terms": "",
     "default_category": "Economy", "kind": "editorial"},
    {"name": "The Business Standard (Analysis)", "type": "rss", "lang": "en",
     "origin": "national", "url": "https://www.tbsnews.net/analysis/rss.xml",
     "default_category": "Economy", "kind": "analysis"},
    {"name": "The Business Standard (Thoughts)", "type": "rss", "lang": "en",
     "origin": "national", "url": "https://www.tbsnews.net/thoughts/rss.xml",
     "default_category": "Public Policy", "kind": "op-ed"},
    {"name": "TBS Bangla (মতামত)", "type": "rss", "lang": "bn", "origin": "national",
     "url": "https://www.tbsnews.net/bangla/opinion/rss.xml",
     "default_category": "Public Policy", "kind": "op-ed"},
    # Bonik Barta spreads opinion over three sections → custom multi-path query.
    {"name": "Bonik Barta", "type": "gnews", "lang": "bn", "origin": "national",
     "query": "site:bonikbarta.com/editorial OR site:bonikbarta.com/categories/opinion "
              "OR site:bonikbarta.com/categories/article",
     "default_category": "Economy", "kind": "column"},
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
        "বাজেট", "ব্যাংক", "বিনিয়োগ", "রিজার্ভ", "শেয়ারবাজার", "কর",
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
        "কৃষি", "কৃষক", "ফসল", "ধান", "খাদ্য নিরাপত্তা", "সার",
        "সেচ", "গম", "মৎস্য", "বীজ",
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
