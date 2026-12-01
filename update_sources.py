"""
Source configuration for the weekly current-affairs pipeline (updates.py).

The problem this file solves: general news is mostly NOT exam material. A week
of Bangladeshi headlines is dominated by road accidents, court dates, party
statements and match reports — none of which a BCS or bank question will ever
ask about. Feeding that to a model and hoping it picks well wastes quota and
produces a section full of noise.

So relevance is decided twice, before Gemini ever sees an article:

  1. SHAPE  — we do not browse "the news". We run queries shaped like the
              questions competitive exams actually ask: who was appointed, what
              rank did Bangladesh get, which treaty was signed, who won what.
              A question-shaped query returns question-shaped articles.
  2. SOURCE — plus a small set of wire/official feeds (BSS, UN News, PIB-style
              outlets) whose ordinary output is disproportionately the kind of
              record-keeping fact exams draw from.

Gemini is then the third filter, and its rubric lives in updates.py.

Editing guidance: each query should describe a CATEGORY OF FACT, not a topic.
"অর্থনীতি" is a topic and returns opinion columns; "রিজার্ভ কত বিলিয়ন" is a fact
shape and returns a number a candidate can memorise.
"""

# Categories must match UPDATE_CATEGORIES in the app (app/lib/updates.js).
CAT_BANGLADESH = "bangladesh"
CAT_INTERNATIONAL = "international"
CAT_SCIENCE = "science"
CAT_ECONOMY = "economy"
CAT_ENVIRONMENT = "environment"
CAT_SPORTS = "sports"

# How far back each COLLECT run looks. Google News `when:` window.
#
# The pipeline collects 4-5 times a day (see .github/workflows/updates.yml) and
# keeps every headline it has seen in the `update_pool` collection, so a run only
# needs to reach back to the previous one with some overlap. A 1-day window at
# 4-hourly runs overlaps each earlier run several times, which is what recovers
# a run GitHub skipped or started hours late. Duplicates cost one pool lookup.
#
# History: the old one-note-per-article design used 2d with 3 items per query,
# which sampled under 5% of what matched. The aggregator keeps every match
# (headlines are cheap; only the nightly run reads articles), so the binding
# limit is Google News' 100-item cap per query — the reason for short windows.
SEARCH_WINDOW = "1d"

# ---------------------------------------------------------------------------
# Question-shaped queries — the primary source.
# `bn` queries run against Bangladeshi Google News, `en` against international.
# ---------------------------------------------------------------------------
EXAM_QUERIES = [
    # ---- appointments & office holders -----------------------------------
    # Classic MCQ: "বর্তমান প্রধান বিচারপতি কে?"
    {"name": "নিয়োগ ও দায়িত্ব গ্রহণ", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(নিযুক্ত OR নিয়োগ OR শপথ OR "দায়িত্ব গ্রহণ") '
              '(প্রধান বিচারপতি OR গভর্নর OR সচিব OR উপাচার্য OR রাষ্ট্রদূত OR চেয়ারম্যান OR মহাপরিচালক)'},
    {"name": "New heads of state & global bodies", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '(sworn in OR appointed OR elected) (president OR prime minister OR '
              '"secretary-general" OR "chief executive") (UN OR IMF OR "World Bank" OR WHO OR WTO)'},

    # ---- awards & honours -------------------------------------------------
    {"name": "পুরস্কার ও পদক", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(পুরস্কার OR পদক OR সম্মাননা) (একুশে OR স্বাধীনতা OR বাংলা একাডেমি OR রাষ্ট্রীয়)'},
    {"name": "International prizes", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '(Nobel OR Pulitzer OR "Booker Prize" OR Oscar OR "Ramon Magsaysay") '
              '(awarded OR winner OR laureate)'},

    # ---- indices, rankings & reports -------------------------------------
    # Exams love a rank and a number: "দুর্নীতি ধারণা সূচকে বাংলাদেশের অবস্থান?"
    {"name": "সূচক ও র‍্যাংকিং", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(সূচক OR র‍্যাংকিং OR প্রতিবেদন) (বাংলাদেশ) (অবস্থান OR স্থান OR শীর্ষে)'},
    {"name": "Global indices & reports", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '("Human Development Index" OR "Corruption Perceptions Index" OR '
              '"Global Hunger Index" OR "Press Freedom Index" OR "Doing Business" OR '
              '"Happiness Report") (rank OR ranking OR report)'},

    # ---- treaties, summits, agreements -----------------------------------
    {"name": "চুক্তি ও সমঝোতা", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(চুক্তি OR সমঝোতা OR "সমঝোতা স্মারক" OR এমওইউ) (বাংলাদেশ) (স্বাক্ষর)'},
    {"name": "Summits & treaties", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '(summit OR treaty OR accord OR "peace deal") (signed OR concluded OR hosted) '
              '(G20 OR ASEAN OR SAARC OR BIMSTEC OR BRICS OR "United Nations" OR NATO)'},

    # ---- economy: figures a candidate must memorise -----------------------
    {"name": "অর্থনৈতিক পরিসংখ্যান", "lang": "bn", "category": CAT_ECONOMY,
     "query": '(রিজার্ভ OR রেমিট্যান্স OR মূল্যস্ফীতি OR "জিডিপি প্রবৃদ্ধি" OR বাজেট) '
              '(বিলিয়ন OR শতাংশ OR কোটি OR রেকর্ড)'},
    {"name": "Bangladesh economy figures", "lang": "en", "category": CAT_ECONOMY,
     "query": 'Bangladesh (GDP growth OR inflation OR remittance OR "foreign reserves" OR export) '
              '(percent OR billion OR record OR forecast)'},

    # ---- science, technology & space -------------------------------------
    {"name": "বিজ্ঞান ও প্রযুক্তি", "lang": "bn", "category": CAT_SCIENCE,
     "query": '(আবিষ্কার OR উদ্ভাবন OR উৎক্ষেপণ OR স্যাটেলাইট OR "মহাকাশ") (প্রথম OR সফল)'},
    {"name": "Science & space milestones", "lang": "en", "category": CAT_SCIENCE,
     "query": '(launched OR discovered OR "first ever" OR breakthrough) '
              '(satellite OR mission OR vaccine OR telescope OR "space agency" OR NASA OR ISRO)'},

    # ---- environment & climate -------------------------------------------
    {"name": "পরিবেশ ও জলবায়ু", "lang": "bn", "category": CAT_ENVIRONMENT,
     "query": '(জলবায়ু OR পরিবেশ OR বনভূমি OR "রামসার" OR "বিশ্ব ঐতিহ্য") '
              '(সম্মেলন OR ঘোষণা OR স্বীকৃতি OR তালিকাভুক্ত)'},
    {"name": "Climate & heritage designations", "lang": "en", "category": CAT_ENVIRONMENT,
     "query": '(UNESCO OR Ramsar OR COP OR IPCC) (World Heritage OR site OR summit OR report OR declared)'},

    # ---- national projects, institutions, laws ---------------------------
    {"name": "প্রকল্প ও অবকাঠামো", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(উদ্বোধন OR চালু OR নির্মাণ সম্পন্ন) (সেতু OR টানেল OR মেট্রোরেল OR বিদ্যুৎকেন্দ্র OR বিমানবন্দর)'},
    {"name": "নতুন আইন ও প্রতিষ্ঠান", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(অনুমোদন OR পাস OR গেজেট OR প্রতিষ্ঠা) (আইন OR অধ্যাদেশ OR নীতিমালা OR কমিশন)'},

    # ---- sport: titles and records only, never fixtures -------------------
    # A live run showed the English version pulling US college and local-league
    # results ("Championship won, standard unchanged for Indiana football"),
    # which no Bangladeshi exam will ever ask about. Naming the specific global
    # competitions keeps it to the handful of results that are examinable.
    {"name": "খেলাধুলার রেকর্ড ও শিরোপা", "lang": "bn", "category": CAT_SPORTS,
     "query": '(চ্যাম্পিয়ন OR শিরোপা OR "বিশ্ব রেকর্ড" OR স্বর্ণপদক) '
              '(বিশ্বকাপ OR অলিম্পিক OR "এশিয়ান গেমস" OR "সাফ চ্যাম্পিয়নশিপ" OR কমনওয়েলথ)'},
    {"name": "World titles & records", "lang": "en", "category": CAT_SPORTS,
     "query": '("world record" OR "gold medal" OR "world champion") '
              '("World Cup" OR Olympics OR "Asian Games" OR "Commonwealth Games" OR "World Championships")'},

    # ---- added 2026-11-30 from a count of 458 current-affairs PYQs in the app's
    # own banks (questions naming a year 2015+). Sport was 21% of them — mostly
    # tennis majors, football's season prizes and cricket tournaments, which the
    # two queries above never reached — and budget/economic-survey figures 23%.
    {"name": "Tennis majors", "lang": "en", "category": CAT_SPORTS,
     "query": '(Wimbledon OR "US Open" OR "French Open" OR "Australian Open") '
              '(wins OR champion OR title) (singles)'},
    {"name": "Football season honours", "lang": "en", "category": CAT_SPORTS,
     "query": '("Ballon d\'Or" OR "Champions League" OR "FIFA The Best" OR "Golden Boot" OR "Copa America" OR Euro) '
              '(wins OR winner OR champions OR final)'},
    {"name": "ক্রিকেটের বড় আসর", "lang": "bn", "category": CAT_SPORTS,
     "query": '(চ্যাম্পিয়ন OR শিরোপা OR "সিরিজ জয়") '
              '("এশিয়া কাপ" OR "চ্যাম্পিয়নস ট্রফি" OR "টেস্ট চ্যাম্পিয়নশিপ" OR বিপিএল OR "যুব বিশ্বকাপ")'},
    {"name": "দেশের রেকর্ড ও প্রথম", "lang": "bn", "category": CAT_SPORTS,
     "query": '("দ্রুততম মানব" OR "দ্রুততম মানবী" OR "জাতীয় রেকর্ড" OR "প্রথম বাংলাদেশি")'},

    {"name": "বাজেট ও অর্থনৈতিক সমীক্ষা", "lang": "bn", "category": CAT_ECONOMY,
     "query": '(বাজেট OR "অর্থনৈতিক সমীক্ষা" OR এডিপি OR "পঞ্চবার্ষিকী পরিকল্পনা") '
              '("কোটি টাকা" OR পাস OR প্রস্তাব OR "মাথাপিছু আয়" OR বরাদ্দ)'},
    {"name": "জরিপ, শুমারি ও ফলাফল", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '(বিবিএস OR জরিপ OR শুমারি OR "পাসের হার") '
              '(সাক্ষরতা OR "গড় আয়ু" OR জনসংখ্যা OR দারিদ্র্য OR বেকারত্ব OR "পাসের হার")'},
    {"name": "নতুন সেবা ও প্রযুক্তি চালু", "lang": "bn", "category": CAT_SCIENCE,
     "query": '("চালু হলো" OR "যাত্রা শুরু" OR "প্রথমবারের মতো") '
              '(সেবা OR ফাইভজি OR ই-পাসপোর্ট OR "কৃত্রিম বুদ্ধিমত্তা" OR স্যাটেলাইট OR অ্যাপ)'},
    {"name": "AI & technology firsts", "lang": "en", "category": CAT_SCIENCE,
     "query": '("artificial intelligence" OR AI OR quantum OR semiconductor) '
              '(law OR act OR "first ever" OR launched OR unveils) (world OR global)'},

    {"name": "আন্তর্জাতিক দিবস ও প্রতিপাদ্য", "lang": "bn", "category": CAT_INTERNATIONAL,
     "query": '(দিবস) (প্রতিপাদ্য OR "এবারের প্রতিপাদ্য")'},
    {"name": "International day themes", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '("World" OR "International") Day "theme" (2026 OR 2027)'},
    {"name": "Elections & new leaders", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '("wins election" OR "election results" OR "sworn in as president" OR '
              '"sworn in as prime minister" OR "new prime minister" OR "new president")'},
    {"name": "বিদেশে নির্বাচন ও নতুন সরকারপ্রধান", "lang": "bn", "category": CAT_INTERNATIONAL,
     "query": '("নির্বাচনে জয়ী" OR "নতুন প্রধানমন্ত্রী" OR "নতুন প্রেসিডেন্ট" OR "শপথ নিলেন")'},
    {"name": "Bloc membership changes", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '(joins OR admitted OR "new member" OR "full member" OR withdraws) '
              '(BRICS OR ASEAN OR NATO OR "United Nations" OR WTO OR "African Union" OR SCO OR OIC OR Commonwealth)'},
    {"name": "WHO certifications & health firsts", "lang": "en", "category": CAT_SCIENCE,
     "query": '(WHO OR "World Health Organization") (certifies OR "free of" OR eliminated OR eradicated OR declares OR approves)'},
    {"name": "Ceasefires & peace deals", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '(ceasefire OR truce OR "peace deal" OR "peace agreement") (signed OR agreed OR brokered OR mediated)'},
    {"name": "যৌথ সামরিক মহড়া", "lang": "bn", "category": CAT_BANGLADESH,
     "query": '("যৌথ মহড়া" OR "সামরিক মহড়া" OR "নৌ মহড়া")'},
    {"name": "Film festivals & culture prizes", "lang": "en", "category": CAT_INTERNATIONAL,
     "query": '("Palme d\'Or" OR Cannes OR "Golden Globe" OR "Golden Bear" OR "Golden Lion" OR "Miss Universe" OR "word of the year")'},
    {"name": "Major disasters (magnitude, scale)", "lang": "en", "category": CAT_ENVIRONMENT,
     "query": '(earthquake magnitude OR "category 5" OR "super typhoon" OR cyclone) (strikes OR hits)'},
]

# ---------------------------------------------------------------------------
# Wire / official feeds — steady supply of record-keeping facts.
# ---------------------------------------------------------------------------
NEWS_FEEDS = [
    # BSS's allNews.xml began returning an HTML page in place of RSS (checked
    # 2026-11-30), so BSS now comes through Google News below.
    {"name": "UN News", "lang": "en", "category": CAT_INTERNATIONAL,
     "url": "https://news.un.org/feed/subscribe/en/news/all/rss.xml"},
]

# ---------------------------------------------------------------------------
# Newspapers' own feeds — every headline, not just question-shaped ones.
# ---------------------------------------------------------------------------
# These give the aggregator what the searches cannot: the SAME event as each
# paper reported it, which is what lets a cluster cite several sources and
# cross-check a number. Most of their headlines are not exam material; the
# free ranking and the one Gemini event call (updates.py) drop those.
#
# All URLs verified 2026-11-30 from a home connection. Papers whose RSS is
# missing or blocked (Jugantor, Kaler Kantho, Samakal, Ittefaq, bdnews24,
# Dhaka Tribune, BSS) are reached through PAPER_SEARCHES instead.
PAPER_FEEDS = [
    {"paper": "The Daily Star", "lang": "en", "url": "https://www.thedailystar.net/frontpage/rss.xml"},
    {"paper": "The Daily Star", "lang": "en", "url": "https://www.thedailystar.net/news/bangladesh/rss.xml"},
    {"paper": "The Business Standard", "lang": "en", "url": "https://www.tbsnews.net/bangladesh/rss.xml"},
    {"paper": "The Business Standard", "lang": "en", "url": "https://www.tbsnews.net/economy/rss.xml"},
    {"paper": "The Business Standard", "lang": "en", "url": "https://www.tbsnews.net/world/rss.xml"},
    {"paper": "টিবিএস বাংলা", "lang": "bn", "url": "https://www.tbsnews.net/bangla/rss.xml"},
    {"paper": "প্রথম আলো", "lang": "bn", "url": "https://www.prothomalo.com/feed/"},
    {"paper": "বিবিসি বাংলা", "lang": "bn", "url": "https://www.bbc.com/bengali/index.xml"},
    # International desks (verified 2026-11-30; The Guardian's world feed was
    # dropped — it answers curl but refuses the pipeline's requests with 403).
    # Without these, world news
    # reached the pool only through Bangladeshi papers' foreign pages. France 24
    # carries much of AFP's wire copy, which AFP itself publishes no feed for.
    {"paper": "BBC News", "lang": "en", "url": "https://feeds.bbci.co.uk/news/world/rss.xml", "intl": True},
    {"paper": "Al Jazeera", "lang": "en", "url": "https://www.aljazeera.com/xml/rss/all.xml", "intl": True},
    {"paper": "France 24", "lang": "en", "url": "https://www.france24.com/en/rss", "intl": True},
    {"paper": "WHO", "lang": "en", "url": "https://www.who.int/rss-feeds/news-english.xml", "intl": True},
]

# Papers with no usable feed, searched through Google News scoped to their
# domain AND to fact-shaped words. Even so, every big daily returns Google's
# 100-item cap in a single 6-hour window (measured 2026-11-30: Jugantor, Samakal,
# Kaler Kantho, Prothom Alo, BSS Bangla), so the query only ORDERS what comes
# back; the real filter is the free ranking plus the one Gemini event call, so
# this volume costs no extra Gemini requests.
PAPER_SEARCH_WINDOW = "6h"
PAPER_FACT_TERMS = {
    "bn": '(নিযুক্ত OR "শপথ নিলেন" OR সূচকে OR "সমঝোতা স্মারক" OR চুক্তি OR উদ্বোধন OR '
          'পুরস্কার OR পদক OR রিজার্ভ OR রেমিট্যান্স OR মূল্যস্ফীতি OR জিডিপি OR অধ্যাদেশ OR '
          'সম্মেলন OR নির্বাচিত OR চ্যাম্পিয়ন OR বিশ্বরেকর্ড)',
    "en": '(appointed OR "sworn in" OR index OR ranking OR agreement OR MoU OR '
          'inaugurated OR award OR reserves OR remittance OR inflation OR GDP OR '
          'ordinance OR summit OR elected OR champion OR "world record")',
}
PAPER_SEARCHES = [
    {"paper": "যুগান্তর", "lang": "bn", "domain": "jugantor.com"},
    {"paper": "কালের কণ্ঠ", "lang": "bn", "domain": "kalerkantho.com"},
    {"paper": "সমকাল", "lang": "bn", "domain": "samakal.com"},
    {"paper": "ইত্তেফাক", "lang": "bn", "domain": "ittefaq.com.bd"},
    {"paper": "বিডিনিউজ২৪", "lang": "bn", "domain": "bangla.bdnews24.com"},
    {"paper": "বাসস", "lang": "bn", "domain": "bssnews.net/bangla"},
    {"paper": "BSS", "lang": "en", "domain": "bssnews.net"},
    {"paper": "Dhaka Tribune", "lang": "en", "domain": "dhakatribune.com"},
    {"paper": "The Financial Express", "lang": "en", "domain": "thefinancialexpress.com.bd"},
    {"paper": "bdnews24.com", "lang": "en", "domain": "bdnews24.com"},
    # The big wire agencies publish no usable RSS (Reuters' and AP's feed URLs
    # return nothing; AFP has none) but all reach Google News — 100, 100 and 63
    # items a day respectively, checked 2026-11-30. Reuters pages usually refuse
    # automated reading, which is fine: its headline still counts as a source in
    # the story's group, and the note is written from a member that can be read.
    {"paper": "Reuters", "lang": "en", "domain": "reuters.com", "intl": True},
    {"paper": "AP", "lang": "en", "domain": "apnews.com", "intl": True},
    {"paper": "AFP", "lang": "en", "domain": "afp.com", "intl": True},
]

# ---------------------------------------------------------------------------
# Established outlets — the ONLY publishers a topic search may bring in.
#
# EXAM_QUERIES search all of Google News, which also returns district portals
# and small online "TV" sites; notes cited those as sources (user, 2026-12-01:
# "main source must always be established newspapers, agencies, TV"). Paper
# feeds and per-paper searches are established by construction.
#
# Matched on the publisher's site (Google News gives it per item) by domain
# suffix; the value is the name shown in the app. Headlines filed before this
# list existed carry only Google's publisher label, so ESTABLISHED_NAMES (the
# display names plus Google's usual spellings) covers those.
# ---------------------------------------------------------------------------
ESTABLISHED = {
    # Bangla dailies
    "prothomalo.com": "প্রথম আলো", "jugantor.com": "যুগান্তর",
    "kalerkantho.com": "কালের কণ্ঠ", "samakal.com": "সমকাল",
    "ittefaq.com.bd": "ইত্তেফাক", "bd-pratidin.com": "বাংলাদেশ প্রতিদিন",
    "dailynayadiganta.com": "নয়া দিগন্ত", "manabzamin.com": "মানবজমিন",
    "bonikbarta.com": "বণিক বার্তা", "ajkerpatrika.com": "আজকের পত্রিকা",
    "jaijaidinbd.com": "যায়যায়দিন", "dailyinqilab.com": "ইনকিলাব",
    "dailyjanakantha.com": "জনকণ্ঠ", "deshrupantor.com": "দেশ রূপান্তর",
    "amardesh.com": "আমার দেশ", "dailyamardesh.com": "আমার দেশ",
    "kalbela.com": "কালবেলা", "sangbad.net.bd": "সংবাদ",
    "bhorerkagoj.com": "ভোরের কাগজ", "alokitobangladesh.com": "আলোকিত বাংলাদেশ",
    # English dailies
    "thedailystar.net": "The Daily Star", "dhakatribune.com": "Dhaka Tribune",
    "tbsnews.net": "The Business Standard", "thefinancialexpress.com.bd": "The Financial Express",
    "newagebd.net": "New Age", "observerbd.com": "Daily Observer",
    "daily-sun.com": "Daily Sun", "newsbangla24.com": "নিউজবাংলা২৪",
    # National online / agencies
    "bdnews24.com": "bdnews24.com", "bssnews.net": "বাসস", "unb.com.bd": "UNB",
    "banglanews24.com": "বাংলানিউজ২৪", "jagonews24.com": "জাগো নিউজ",
    "risingbd.com": "রাইজিংবিডি", "dhakapost.com": "ঢাকা পোস্ট",
    "bbc.com": "BBC", "bbc.co.uk": "BBC",
    # TV
    "somoynews.tv": "সময় টিভি", "jamuna.tv": "যমুনা টিভি",
    "channel24bd.tv": "চ্যানেল২৪", "ntvbd.com": "এনটিভি",
    "channelionline.com": "চ্যানেল আই", "ekattor.tv": "একাত্তর টিভি",
    "rtvonline.com": "আরটিভি", "independent24.com": "ইনডিপেনডেন্ট টিভি",
    "ekhon.tv": "এখন টিভি", "dbcnews.tv": "ডিবিসি নিউজ",
    "atnnewstv.com": "এটিএন নিউজ", "atnbangla.tv": "এটিএন বাংলা",
    "news24bd.tv": "নিউজ২৪", "btv.gov.bd": "বিটিভি",
    # International agencies and media
    "reuters.com": "Reuters", "apnews.com": "AP", "afp.com": "AFP",
    "aljazeera.com": "Al Jazeera", "france24.com": "France 24", "dw.com": "DW",
    "theguardian.com": "The Guardian", "nytimes.com": "The New York Times",
    "washingtonpost.com": "The Washington Post", "cnn.com": "CNN",
    "bloomberg.com": "Bloomberg", "ft.com": "Financial Times",
    "economist.com": "The Economist", "wsj.com": "The Wall Street Journal",
    "nikkei.com": "Nikkei Asia", "scmp.com": "South China Morning Post",
    "thehindu.com": "The Hindu", "hindustantimes.com": "Hindustan Times",
    "indianexpress.com": "The Indian Express", "ndtv.com": "NDTV",
    "timesofindia.indiatimes.com": "The Times of India", "dawn.com": "Dawn",
    "xinhuanet.com": "Xinhua", "news.cn": "Xinhua", "aa.com.tr": "Anadolu Agency",
    "voanews.com": "VOA", "npr.org": "NPR", "abc.net.au": "ABC News",
    # Sport (results and awards are exam material)
    "espncricinfo.com": "ESPNcricinfo", "espn.com": "ESPN", "skysports.com": "Sky Sports",
    "fifa.com": "FIFA", "uefa.com": "UEFA", "icc-cricket.com": "ICC",
    "olympics.com": "Olympics", "atptour.com": "ATP", "wtatennis.com": "WTA",
    # Official bodies — primary sources
    "un.org": "UN", "who.int": "WHO", "worldbank.org": "World Bank", "imf.org": "IMF",
    "adb.org": "ADB", "undp.org": "UNDP", "unicef.org": "UNICEF", "unesco.org": "UNESCO",
    "nobelprize.org": "Nobel Prize", "gov.bd": "বাংলাদেশ সরকার", "bb.org.bd": "বাংলাদেশ ব্যাংক",
    "bbs.gov.bd": "বিবিএস",
}

# Google's usual publisher labels for the outlets above (lower-cased, without
# a leading "the"/"দৈনিক"), for headlines filed before ESTABLISHED existed.
_EXTRA_NAMES = [
    "prothom alo", "jugantor", "kaler kantho", "samakal", "ittefaq", "the daily ittefaq",
    "bangladesh pratidin", "naya diganta", "manab zamin", "bonik barta", "ajker patrika",
    "jaijaidin", "inqilab", "janakantha", "desh rupantor", "amar desh", "kalbela",
    "daily star", "business standard", "tbs news", "financial express", "new age",
    "daily observer", "daily sun", "bdnews24", "bss", "bangladesh sangbad sangstha",
    "banglanews24", "jago news", "jagonews24", "risingbd", "dhaka post", "bbc news",
    "bbc bangla", "বিবিসি বাংলা", "somoy news", "somoy tv", "jamuna television", "jamuna tv",
    "channel 24", "ntv", "channel i", "ekattor", "ekattor tv", "rtv", "independent television",
    "ekhon", "dbc news", "atn news", "news24", "associated press", "ap news",
    "agence france-presse", "deutsche welle", "guardian", "new york times",
    "washington post", "times of india", "hindu", "south china morning post",
    "anadolu", "un news", "world health organization", "টিবিএস বাংলা",
]


def _norm_name(name):
    n = (name or "").strip().lower()
    for prefix in ("the ", "দৈনিক "):
        if n.startswith(prefix):
            n = n[len(prefix):]
    return " ".join(n.split())


ESTABLISHED_NAMES = {_norm_name(v) for v in ESTABLISHED.values()} | {_norm_name(x) for x in _EXTRA_NAMES}


def established_site(href):
    """Display name for a publisher site URL if it is an established outlet, else None."""
    host = (href or "").split("://", 1)[-1].split("/", 1)[0].lower()
    host = host[4:] if host.startswith("www.") else host
    for domain, name in ESTABLISHED.items():
        if host == domain or host.endswith("." + domain):
            return name
    return None


def established_name(name):
    """Is this publisher label one of the established outlets?"""
    return _norm_name(name) in ESTABLISHED_NAMES


# ---------------------------------------------------------------------------
# Hard exclusions — dropped before Gemini, on title alone. Cheap insurance, not
# the main filter: a live run over all 18 queries caught only 11 of ~1,170
# headlines, because question-shaped queries already avoid crime reporting.
# Its real job is the handful of noisy matches those queries do let through.
#
# ASCII entries match on word boundaries (see `blocked()` in updates.py), so
# "vs" cannot fire inside "advisers" and "NBA" cannot fire inside a URL.
# ---------------------------------------------------------------------------
BLOCK_PATTERNS = [
    # Bengali — crime, accidents, agitation
    "সড়ক দুর্ঘটনা", "নিহত", "আহত", "গ্রেপ্তার", "মামলা", "রিমান্ড", "আটক",
    "ধর্ষণ", "খুন", "লাশ", "অগ্নিকাণ্ড", "চুরি", "ডাকাতি", "সংঘর্ষ",
    "শোক", "জানাজা", "বিক্ষোভ", "হরতাল", "অবরোধ",
    # English — crime, accidents, agitation
    "killed", "injured", "arrested", "jailed", "remand", "murder",
    "rape", "robbery", "fire broke", "road crash", "accident",
    "protest", "clash", "strike called", "obituary",
    # Fixtures and local leagues — never examinable, and the sports queries
    # attract them ("Championship won ... for Indiana football").
    "match preview", "live score", "playing xi", "squad announced",
    "vs", "nfl", "nba", "mlb", "college football", "high school",
    "premier league", "transfer window",
    # Opinion/speculation shapes that slipped past the topical queries.
    "opinion", "reflections on", "what to expect", "could be", "may be set to",
]
