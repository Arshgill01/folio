"""Chapter sitting planner, progression model, intent/exclusion parser, and offline + Prism ranking."""
from __future__ import annotations

from collections import OrderedDict
import math
import os
import re
from typing import Any

import pymupdf as fitz

WORDS_PER_MINUTE = 220

# Bounded LRU cache: (path, mtime_ns, size) -> (doc_page_count, {page_1based: word_count})
_PDF_WORD_CACHE: OrderedDict[tuple[str, int, int], tuple[int, dict[int, int]]] = OrderedDict()
_PDF_WORD_CACHE_MAX = 128

_WORD_NUMBERS: dict[str, int] = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "twelve": 12,
    "fifteen": 15,
    "twenty": 20,
    "twenty-five": 25,
    "thirty": 30,
    "forty": 40,
    "forty-five": 45,
    "fifty": 50,
    "sixty": 60,
    "ninety": 90,
}

_LIGHT_TOKENS = {
    "light", "tired", "fried", "exhausted", "burnt", "burnout", "sleepy",
    "bedtime", "bed", "uplifting", "unwind", "relax", "relaxing", "easy", "gentle", "casual",
    "chill", "drained", "breezy", "effortless", "cozy", "resting",
}
_DEEP_TOKENS = {
    "deep", "dense", "rigorous", "challenging", "intense", "focused",
    "sharp", "energized", "demanding", "analytical", "meaty", "thorough",
    "hardcore", "advanced", "formal",
}
_REFLECTIVE_TOKENS = {
    "reflective", "calm", "contemplative", "mindful", "meditative",
    "grounded", "clarity", "overwhelmed", "scattered", "anxious",
    "unmotivated",
}
_SHORT_TOKENS = {"quick", "brief", "short", "fast", "bite", "finishable"}

_NEG_HEAVY_MODS = {
    "heavy", "dense", "hard", "difficult", "complex", "intense",
    "overwhelming", "exhausting", "draining", "tedious", "complicated",
    "advanced", "steep", "grueling", "academic",
}
_NEG_LIGHT_MODS = {
    "light", "easy", "casual", "fluffy", "shallow", "simple",
    "basic", "trivial", "bedtime", "breezy",
}
_NEG_DURATION_MODS = {"long", "lengthy", "endless", "forever", "huge", "massive"}

_STOPWORDS = {
    "i", "me", "my", "mine", "myself", "we", "us", "our", "you", "your",
    "he", "she", "it", "its", "they", "them", "their",
    "a", "an", "the", "and", "or", "but", "if", "so", "as", "at", "by",
    "for", "from", "in", "into", "of", "on", "onto", "to", "up", "with",
    "is", "am", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had", "having",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "want", "wants", "wanted", "need", "needs", "like", "love", "prefer",
    "give", "show", "recommend", "suggest", "pick", "find", "get", "let",
    "read", "reading", "reads", "book", "books", "chapter", "chapters",
    "page", "pages", "section", "sections", "part", "sitting", "session",
    "something", "anything", "nothing", "everything", "some", "any",
    "about", "around", "over", "under", "less", "more", "most", "least",
    "than", "then", "that", "this", "these", "those", "what", "which",
    "who", "whom", "when", "where", "why", "how",
    "today", "tonight", "now", "right", "just", "only", "also", "very",
    "too", "really", "quite", "pretty", "super", "extremely", "overly",
    "good", "great", "nice", "best", "clear", "clean", "honest", "solid",
    "please", "thanks", "maybe", "perhaps", "bit", "little", "few",
    "min", "mins", "minute", "minutes", "hr", "hrs", "hour", "hours",
    "half", "quarter", "time", "got", "left", "free", "spare", "break",
    "before", "after", "during", "while", "between",
    "continue", "continuing", "resume", "resuming", "next", "current",
    "review", "reviewing", "revisit", "revisiting", "reread", "rereading",
    "start", "begin", "open", "finish", "keep", "where", "off",
    "mood", "feeling", "feel", "energy", "brain", "head",
    "other", "another", "else", "instead", "rather", "except", "without",
    "not", "no", "nor", "never", "skip", "avoid", "excluding", "exclude",
    "stuff", "thing", "things", "one", "ones", "way", "ways",
}

# Idioms that contain "no"/"not"/"don't" without expressing a topic exclusion
_CONVERSATIONAL_NEG_RE = re.compile(
    r"\b(?:"
    r"no\s+(?:idea|clue|preference|particular|specific|rush|hurry|problem|worries|doubt|matter)|"
    r"not\s+(?:sure|certain|knowing)|"
    r"(?:don'?t|do\s+not)\s+(?:know|mind|care)"
    r")\b",
    re.I,
)

# Shelf & domain semantic affinities (used as gentle secondary signals behind lexical matches)
_SHELF_SYNONYMS: dict[str, set[str]] = {
    "cs_ml": {
        "cs", "ml", "ai", "rl", "llm", "llms", "rlhf", "coding", "code",
        "programming", "software", "computer", "computing", "technical",
        "tech", "systems", "distributed", "backend", "microservice",
        "microservices", "algorithm", "algorithms", "machine", "neural",
        "alignment", "latency", "database", "databases", "storage",
        "concurrency", "network", "networking", "architecture", "engineering",
    },
    "math_eng": {
        "math", "maths", "mathematics", "mathematical", "calculus", "algebra",
        "linear", "probability", "statistics", "statistical", "physics",
        "proof", "proofs", "theorem", "theorems", "equation", "equations",
        "quantitative", "geometry", "optimization",
    },
    "languages": {
        "language", "languages", "foreign", "vocabulary", "vocab", "grammar",
        "bilingual", "graded", "german", "deutsch", "french", "spanish",
        "italian", "japanese", "hindi", "translation", "a2", "b1", "b2",
    },
    "fiction_narrative": {
        "fiction", "novel", "novels", "story", "stories", "narrative",
        "literature", "literary", "character", "characters", "plot",
        "prose", "biography", "memoir", "tale", "tales", "fable",
    },
    "philosophy_mind": {
        "philosophy", "philosophical", "stoic", "stoicism", "mind",
        "mindfulness", "psychology", "psychological", "wisdom", "reflection",
        "ethics", "moral", "virtue", "tranquility", "focus", "attention",
        "habit", "habits", "craft", "creativity", "creative", "discipline",
        "procrastination", "thinking", "meditation", "meditations",
        "execution", "shipping", "project", "projects",
    },
}

# Broad shelf-level exclusion triggers (only exclude whole shelf when broad category is negated)
_BROAD_SHELF_EXCLUSIONS: dict[str, set[str]] = {
    "cs_ml": {"cs", "technical", "tech", "coding", "programming", "computer", "software"},
    "math_eng": {"math", "maths", "mathematics", "mathematical", "equations", "proofs", "calculus"},
    "languages": {"german", "deutsch", "languages", "foreign"},
    "fiction_narrative": {"fiction", "novel", "novels"},
    "philosophy_mind": {"philosophy", "philosophical"},
}

# Sub-domain concept expansions so "no ML" excludes RLHF without excluding Systems
_CONCEPT_EXPANSIONS: dict[str, set[str]] = {
    "ml": {"ml", "rlhf", "ppo", "dpo", "grpo", "sft", "reward", "reinforcement", "neural", "policy", "llm"},
    "ai": {"ai", "ml", "rlhf", "ppo", "dpo", "grpo", "reward", "reinforcement", "llm", "alignment"},
    "rlhf": {"rlhf", "ppo", "dpo", "grpo", "reward", "kl", "bradley", "preference"},
    "systems": {"systems", "latency", "queue", "queues", "backpressure", "hedged", "idempotent", "microservice", "replica", "shard"},
    "german": {"german", "deutsch", "geschichten", "kurze", "abend", "regenschirm", "kaffee", "münchen", "berlin", "bäckerei", "zug", "wien"},
    "deutsch": {"german", "deutsch", "geschichten", "kurze", "abend", "regenschirm", "kaffee", "wien"},
    "french": {"french", "français", "dialogues", "quotidien", "boulangerie", "gare"},
    "vienna": {"vienna", "wien"},
    "munich": {"munich", "münchen"},
    "stoic": {"stoic", "stoicism", "meditations", "aurelius", "marcus", "seneca", "citadel", "tranquility"},
    "stoicism": {"stoic", "stoicism", "meditations", "aurelius", "marcus", "seneca", "citadel", "tranquility"},
    "philosophy": {"philosophy", "stoic", "meditations", "aurelius", "marcus", "seneca", "citadel", "tranquility"},
    "story": {"story", "stories", "geschichten", "tale", "tales", "fiction", "novel"},
    "stories": {"story", "stories", "geschichten", "tale", "tales", "fiction", "novel"},
    "math": {"math", "mathematics", "theorem", "proof", "proofs", "equation", "equations", "calculus", "algebra"},
}

_GERMAN_MARKERS = {
    "der", "die", "das", "und", "für", "den", "im", "am", "auf", "mit",
    "ein", "eine", "nicht", "sich", "geschichten", "kurze", "abend",
    "morgen", "morgens", "zug", "kaffee", "regenschirm", "stadt",
}


def _stem(word: str) -> str:
    """Lightweight deterministic English morphological normalizer (zero external dependencies)."""
    w = word.casefold()
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    for suf, rep in (
        ("izations", "ize"),
        ("isations", "ize"),
        ("ization", "ize"),
        ("isation", "ize"),
        ("ications", "ic"),
        ("ication", "ic"),
        ("encies", "ent"),
        ("ency", "ent"),
        ("ances", "ant"),
        ("ance", "ant"),
    ):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)] + rep
            break
    for suf in (
        "ations", "ation", "itions", "ition", "ments", "ment",
        "nesses", "ness", "ities", "ity", "isms", "ism", "ists", "ist",
        "ings", "ing", "able", "ible", "iers", "ier", "ers", "er", "ed",
        "ize", "ise", "ions", "ion", "ent", "ant", "ive", "ous", "al",
    ):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            root = w[: -len(suf)]
            if len(root) >= 4 and root[-1] == root[-2] and root[-1] in "bdfgmnprt":
                root = root[:-1]
            return root
    # Handle short verb stems with doubled consonant like shipping -> ship, running -> run
    if w.endswith("ing") and len(w) >= 7 and w[-4] == w[-5] and w[-4] in "bdfgmnprt":
        return w[:-4]
    if w.endswith(("ches", "shes", "xes", "zes", "sses")) and len(w) > 5:
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 4:
        return w[:-1]
    if w.endswith("e") and len(w) > 5:
        return w[:-1]
    return w


def _raw_tokens(text: str) -> list[str]:
    return re.findall(r"[a-zA-Z0-9\u00c0-\u024f]{2,}", (text or "").casefold())


def parse_budget_minutes(intent: str) -> int | None:
    """Extract reader's sitting time budget in minutes from natural language."""
    if not intent:
        return None
    low = intent.casefold().replace("मिनट", "min").replace("घंटे", "hours").replace("घंटा", "hour")
    for word, num in (("एक", 1), ("दो", 2), ("तीन", 3), ("पाँच", 5), ("पांच", 5), ("दस", 10),
                      ("पंद्रह", 15), ("बीस", 20), ("तीस", 30)):
        low = re.sub(rf"{word}(?=\s+(?:min|hour))", str(num), low)

    # Range expression like "10-15 min" or "10 to 15 minutes" -> upper bound of budget
    m_range = re.search(
        r"\b(\d{1,3})\s*(?:to|–|—|-)\s*(\d{1,3})\s*(?:min(?:ute)?s?|m)\b",
        low,
    )
    if m_range:
        hi = int(m_range.group(2))
        if 1 <= hi <= 600:
            return hi

    total = 0.0
    found = False

    # Decimal or integer hours ("1.5 hours", "2 hrs", "1h")
    m_hr = re.search(r"(?<![.\d])\b(\d+(?:\.\d+)?)\s*[- ]?(?:hours?|hrs?|h)\b", low)
    if m_hr:
        total += float(m_hr.group(1)) * 60.0
        found = True

    # Integer minutes ("15 min", "12-minute", "20m")
    m_min = re.search(r"(?<![.\d])\b(\d{1,3})\s*[- ]?(?:min(?:ute)?s?|m)\b", low)
    if m_min:
        total += int(m_min.group(1))
        found = True

    if found:
        mins_int = int(round(total))
        return mins_int if 1 <= mins_int <= 600 else None

    if re.search(r"\bhalf\s+(?:an?\s+)?hour\b", low):
        return 30
    if re.search(r"\bquarter\s+(?:of\s+an?\s+)?hour\b", low):
        return 15
    if re.search(r"\ban\s+hour\b", low):
        return 60

    # Word-number minutes ("fifteen minutes", "ten-minute read")
    m_word = re.search(
        r"\b(" + "|".join(sorted(_WORD_NUMBERS, key=len, reverse=True)) + r")\s*[- ]?(?:min(?:ute)?s?)\b",
        low,
    )
    if m_word:
        return _WORD_NUMBERS[m_word.group(1)]

    return None


budget = parse_budget_minutes


def page_cost(page: fitz.Page, wpm: int = WORDS_PER_MINUTE) -> float:
    """Estimate reading cost of a PDF page in word-equivalents (90s fallback for scans/diagrams)."""
    words = len(page.get_text("text").split())
    return float(words) if words >= 25 else 1.5 * wpm


def _cost_from_word_count(words: int, wpm: int) -> float:
    return float(words) if words >= 25 else 1.5 * wpm


def fit_sitting(
    chapter: dict[str, Any],
    max_minutes: int | None,
    wpm: int = WORDS_PER_MINUTE,
    page_words_cache: dict[str, dict[int, int]] | None = None,
) -> dict[str, Any] | None:
    """Fit consecutive whole pages from the reader's unfinished position without mutating stored chapter bounds."""
    if wpm <= 0:
        wpm = WORDS_PER_MINUTE
    if max_minutes is not None and max_minutes <= 0:
        return None

    ch = dict(chapter)
    path = ch.pop("book_path", None)
    ch_start = int(ch.get("chapter_start_page") or ch["start_page"])
    ch_end = int(ch.get("chapter_end_page") or ch["end_page"])
    if ch_end < ch_start or ch_start < 1:
        return None

    ch["chapter_start_page"] = ch_start
    ch["chapter_end_page"] = ch_end

    last_read = int(ch.get("last_read_page") or 0)
    if not ch.get("completed_at") and ch_start <= last_read <= ch_end:
        sit_start = last_read
    else:
        sit_start = ch_start
    ch["start_page"] = sit_start

    # Synthetic fallback ONLY when no backing PDF path is provided in unit tests
    if not path:
        span = max(1, ch_end - ch_start + 1)
        rem_span = max(1, ch_end - sit_start + 1)
        base_words = max(float(WORDS_PER_MINUTE), float(ch.get("est_min") or 5) * WORDS_PER_MINUTE)
        words_per_page = base_words / span
        total = 0.0
        sit_end = sit_start - 1
        for n in range(sit_start, ch_end + 1):
            if max_minutes is not None and total + words_per_page > max_minutes * wpm:
                break
            total += words_per_page
            sit_end = n
        if not total or sit_end < sit_start:
            return None
        ch["end_page"] = sit_end
        ch["est_min"] = max(1, math.ceil(total / wpm))
        return ch

    # Fast path when no budget is requested, starting at chapter start, and using default 220 wpm
    # UNLESS DB est_min hit legacy 45-min cap on a very long chapter (>28 pages), where measuring is exact.
    if (
        max_minutes is None
        and sit_start == ch_start
        and wpm == WORDS_PER_MINUTE
        and (ch_end - ch_start + 1) <= 28
        and int(ch.get("est_min") or 0) > 0
        and page_words_cache is None
    ):
        ch["end_page"] = ch_end
        return ch

    total = 0.0
    sit_end = sit_start - 1
    path_key = str(path)

    try:
        st = os.stat(path_key)
        stat_key = (path_key, st.st_mtime_ns, st.st_size)
    except OSError:
        return None

    cached_entry = _PDF_WORD_CACHE.get(stat_key)
    if cached_entry is not None:
        _PDF_WORD_CACHE.move_to_end(stat_key)
        doc_len, book_cache = cached_entry
    else:
        doc_len = -1
        book_cache = {}

    if page_words_cache is not None:
        req_cache = page_words_cache.setdefault(path_key, book_cache)
        if req_cache is not book_cache and book_cache:
            req_cache.update(book_cache)
        book_cache = req_cache

    try:
        if all(n in book_cache for n in range(sit_start, ch_end + 1)):
            for n in range(sit_start, ch_end + 1):
                cost = _cost_from_word_count(book_cache[n], wpm)
                if max_minutes is not None and total + cost > max_minutes * wpm:
                    break
                total += cost
                sit_end = n
        else:
            with fitz.open(path_key) as doc:
                doc_len = len(doc)
                if sit_start < 1 or ch_end > doc_len:
                    return None
                for n in range(sit_start, ch_end + 1):
                    if n in book_cache:
                        words = book_cache[n]
                    else:
                        words = len(doc[n - 1].get_text("text").split())
                        book_cache[n] = words
                    cost = _cost_from_word_count(words, wpm)
                    if max_minutes is not None and total + cost > max_minutes * wpm:
                        break
                    total += cost
                    sit_end = n
                _PDF_WORD_CACHE[stat_key] = (doc_len, book_cache)
                if len(_PDF_WORD_CACHE) > _PDF_WORD_CACHE_MAX:
                    _PDF_WORD_CACHE.popitem(last=False)
    except (OSError, fitz.FileDataError, IndexError, RuntimeError):
        return None

    if not total or sit_end < sit_start:
        return None

    ch["end_page"] = sit_end
    ch["est_min"] = max(1, math.ceil(total / wpm))
    return ch


session = fit_sitting


# Negation pattern capturing trigger + negated clause
_NEG_CLAUSE_RE = re.compile(
    r"(?:^|(?<=[,.;!?\s—–\-]))"
    r"(?P<prefix>(?:to|on|about|for|starting|living|working|alignment|optimization)\s+)?"
    r"(?P<trig>"
    r"except(?:\s+for)?|excluding|exclude|other\s+than|"
    r"anything\s+(?:but|except(?:\s+for)?|other\s+than)|"
    r"nothing(?:\s+(?:about|on|with|in))?|"
    r"instead\s+of|rather\s+than|don'?t\s+(?:want|give(?:\s+me)?|recommend|show)|"
    r"do\s+not\s+(?:want|give(?:\s+me)?|recommend|show)|"
    r"(?:tired|sick|bored)\s+of|skip(?:ping)?|avoid(?:ing)?|without|not|no"
    r")\s+"
    r"(?P<body>[^,.;!?—–()]+)",
    re.I,
)

_CLAUSE_STOP_RE = re.compile(
    r"\b(?:but|instead|give|want|prefer|show|recommend|pick|find|please|"
    r"in\s+\d+|for\s+\d+|\d+\s*[- ]?(?:min|minute|minutes|m|hr|hrs|hour|hours))\b",
    re.I,
)


def parse_intent(query: str, max_minutes: int | None = None) -> dict[str, Any]:
    """Parse topic terms, mood/cognitive energy, time budget, continuation/review intent, and exclusions."""
    raw = (query or "").strip()
    low = raw.casefold()

    eff_budget = max_minutes if max_minutes is not None else parse_budget_minutes(raw)
    wants_review = bool(re.search(r"\b(?:review|revisit|re-?read|refresh)(?:ing|s|ed)?\b", low))
    wants_continue = bool(
        re.search(
            r"\b(?:continue|continuing|resume|resuming|pick\s+up|where\s+i\s+left|keep\s+reading|current\s+book|in\s+progress)\b",
            low,
        )
    )

    # Mask conversational non-exclusion idioms first ("I have no idea", "not sure", "no preference")
    working = _CONVERSATIONAL_NEG_RE.sub(" ", low)

    excluded_terms: set[str] = set()
    excluded_stems: set[str] = set()
    excluded_phrases: list[str] = []
    excluded_shelves: set[str] = set()
    raw_neg_phrases: list[str] = []
    spans_to_strip: list[tuple[int, int]] = []

    max_load_cap: float | None = None
    min_load_floor: float | None = None
    neg_forced_mood: str | None = None
    neg_wants_short = False

    for m in _NEG_CLAUSE_RE.finditer(working):
        prefix = (m.group("prefix") or "").strip()
        trig = m.group("trig").strip()
        body = m.group("body").strip()

        # Guard topic phrases such as "how to avoid X", "on avoiding distraction", "starting without friction"
        if prefix and trig in ("avoid", "avoiding", "without"):
            continue
        if trig == "avoiding" and m.start() > 0:
            prev_slice = working[max(0, m.start() - 18) : m.start()]
            if re.search(r"\b(?:on|about|to|for|&|and)\s*$", prev_slice):
                continue
        if trig == "not" and m.start() >= 4 and working[max(0, m.start() - 5) : m.start()].strip().endswith("why"):
            continue

        # Trim body at contrast or time-budget transition
        stop_m = _CLAUSE_STOP_RE.search(body)
        if stop_m:
            neg_end = m.start("body") + stop_m.start()
            body = body[: stop_m.start()].strip()
        else:
            neg_end = m.end()

        if not body:
            continue

        raw_neg_phrases.append(f"{trig} {body}".strip())
        spans_to_strip.append((m.start("trig"), neg_end))

        neg_toks = _raw_tokens(body)
        content_neg: list[str] = []
        for t in neg_toks:
            if t in _NEG_HEAVY_MODS:
                neg_forced_mood = "light"
                max_load_cap = 2.1
                continue
            if t in _NEG_LIGHT_MODS:
                neg_forced_mood = "deep"
                min_load_floor = 1.85
                continue
            if t in _NEG_DURATION_MODS:
                neg_wants_short = True
                continue
            if t in _STOPWORDS or t.isdigit():
                continue
            content_neg.append(t)

        for shelf_id, triggers in _BROAD_SHELF_EXCLUSIONS.items():
            if any(t in triggers for t in content_neg):
                excluded_shelves.add(shelf_id)

        for t in content_neg:
            excluded_terms.add(t)
            if len(t) >= 4:
                excluded_stems.add(_stem(t))
            if t in _CONCEPT_EXPANSIONS:
                for exp in _CONCEPT_EXPANSIONS[t]:
                    excluded_terms.add(exp)
                    if len(exp) >= 4:
                        excluded_stems.add(_stem(exp))

        # Keep multi-word negated phrase (e.g. "reward hacking", "predictable systems")
        if len(content_neg) >= 2:
            excluded_phrases.append(" ".join(content_neg))

    # Strip negated spans & explicit time-budget expressions before extracting positive signals
    pos_chars = list(working)
    for a, b in spans_to_strip:
        for idx in range(max(0, a), min(len(pos_chars), b)):
            pos_chars[idx] = " "
    pos_text = "".join(pos_chars)
    pos_text = re.sub(
        r"\b\d+(?:\.\d+)?\s*(?:to|–|—|-)?\s*\d*\s*(?:min(?:ute)?s?|m|hours?|hrs?|h)\b",
        " ",
        pos_text,
    )
    pos_text = re.sub(
        r"\b(?:" + "|".join(sorted(_WORD_NUMBERS, key=len, reverse=True)) + r")\s*[- ]?(?:min(?:ute)?s?|hours?|hrs?)\b",
        " ",
        pos_text,
    )

    pos_raw = _raw_tokens(pos_text)
    pos_set = set(pos_raw)

    # Mood detection from positive clause + negated difficulty modifiers
    has_light = bool(pos_set & _LIGHT_TOKENS) or ("wind down" in pos_text) or ("low energy" in pos_text)
    has_deep = (
        bool(pos_set & _DEEP_TOKENS)
        or ("high energy" in pos_text)
        or ("deep dive" in pos_text)
        or bool(re.search(r"\b(?:sharp|deep|high|morning|intense)\s+focus\b", pos_text))
    )
    has_reflective = bool(pos_set & _REFLECTIVE_TOKENS)
    wants_short = bool(pos_set & _SHORT_TOKENS) or neg_wants_short

    mood: str | None = None
    if has_light or neg_forced_mood == "light":
        mood = "light"
    elif has_deep or neg_forced_mood == "deep":
        mood = "deep"
    elif has_reflective:
        mood = "reflective"

    # Strip situational time-of-day / energy / study-block framing before extracting topic keywords
    topic_source = re.sub(
        r"\b(?:(?:sharp|deep|high|full|morning|evening|night)\s+focus|(?:low|high)\s+energy|wind\s+down)\b",
        " ",
        pos_text,
    )
    topic_source = re.sub(
        r"\b(?:this|in\s+the|before|after)\s+(?:morning|afternoon|evening|night|work|bed|lunch|commute)\b",
        " ",
        topic_source,
    )
    topic_source = re.sub(
        r"\b(?:morning|afternoon|evening|night|daily|weekend)\s+(?:block|session|sitting|study|read|reading|routine|break)\b",
        " ",
        topic_source,
    )
    topic_raw = _raw_tokens(topic_source)

    # Extract positive topic tokens (preserving order, deduplicated, excluding pure mood/stopwords)
    pure_mood_only = (_LIGHT_TOKENS | _DEEP_TOKENS | _SHORT_TOKENS | {"study", "block"}) - {
        "technical", "formal", "calm", "clarity",
    }
    topic_tokens: list[str] = []
    seen_topic: set[str] = set()
    for t in topic_raw:
        if t in seen_topic or t in _STOPWORDS or t in pure_mood_only:
            continue
        if t in excluded_terms:
            continue
        if t.isdigit() and t not in {"429", "503", "99"}:
            continue
        seen_topic.add(t)
        topic_tokens.append(t)

    if re.search(r"कहानी|कहानियाँ|उपन्यास", raw):
        topic_tokens.append("fiction")

    # If a positive topic explicitly targets a shelf that was broadly excluded (e.g. "CS systems, not coding tutorials"),
    # let the explicit positive topic refine rather than wipe out the whole shelf.
    shelf_affinities: dict[str, float] = {}
    for shelf_id, syns in _SHELF_SYNONYMS.items():
        hits = sum(1 for t in topic_tokens if t in syns)
        if hits:
            shelf_affinities[shelf_id] = min(2.6, 1.15 * hits)
            if shelf_id in excluded_shelves and any(t not in _BROAD_SHELF_EXCLUSIONS.get(shelf_id, set()) for t in topic_tokens if t in syns):
                excluded_shelves.discard(shelf_id)

    topic_stems = {_stem(t) for t in topic_tokens if len(t) >= 4}
    topic_bigrams = [(topic_tokens[i], topic_tokens[i + 1]) for i in range(len(topic_tokens) - 1)]

    language_cues: set[str] = set()
    if {"german", "deutsch", "a2", "b1"} & set(topic_tokens):
        if {"german", "deutsch"} & set(topic_tokens):
            language_cues.add("german")
    if {"french", "français"} & set(topic_tokens):
        language_cues.add("french")

    constraints_summary: dict[str, Any] = {}
    if eff_budget is not None:
        constraints_summary["max_minutes"] = eff_budget
    if mood:
        constraints_summary["mood"] = mood
    if topic_tokens:
        constraints_summary["topics"] = topic_tokens[:8]
    if excluded_terms or excluded_shelves:
        constraints_summary["exclude"] = sorted((excluded_terms | excluded_shelves))[:10]
    if wants_continue:
        constraints_summary["prefer_in_progress"] = True
    if wants_review:
        constraints_summary["review_completed"] = True

    topical_tokens = [t for t in topic_tokens if t not in _NON_TOPICAL_MODIFIERS]
    specific_topic_tokens = [t for t in topical_tokens if t not in _BROAD_GENRE_TOKENS]

    return {
        "raw": raw,
        "budget_minutes": eff_budget,
        "wants_review": wants_review,
        "wants_continue": wants_continue,
        "wants_short_chapter": wants_short,
        "mood": mood,
        "topic_tokens": topic_tokens,
        "topical_tokens": topical_tokens,
        "specific_topic_tokens": specific_topic_tokens,
        "topic_stems": topic_stems,
        "topic_bigrams": topic_bigrams,
        "shelf_affinities": shelf_affinities,
        "language_cues": language_cues,
        "excluded_terms": excluded_terms,
        "excluded_stems": excluded_stems,
        "excluded_phrases": excluded_phrases,
        "excluded_shelves": excluded_shelves,
        "raw_neg_phrases": raw_neg_phrases,
        "max_load_cap": max_load_cap,
        "min_load_floor": min_load_floor,
        "has_topic_query": bool(topic_tokens),
        "has_exclusions": bool(excluded_terms or excluded_shelves or max_load_cap is not None or min_load_floor is not None),
        "constraints_summary": constraints_summary,
    }


def annotate_progression(all_chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotate each chapter with its sequential progression state inside its book."""
    by_book: dict[str, list[dict[str, Any]]] = {}
    copied: list[dict[str, Any]] = []
    for pos, raw in enumerate(all_chapters):
        c = dict(raw)
        c["_orig_pos"] = pos
        bkey = str(c.get("book_id") or c.get("book_title") or c.get("id") or pos)
        by_book.setdefault(bkey, []).append(c)
        copied.append(c)

    for bkey, chs in by_book.items():
        ordered = sorted(
            chs,
            key=lambda x: (
                int(x.get("idx") or 0),
                int(x.get("chapter_start_page") or x.get("start_page") or 0),
                int(x["_orig_pos"]),
            ),
        )
        completed_indices = [i for i, x in enumerate(ordered) if x.get("completed_at")]
        in_prog_indices = [
            i
            for i, x in enumerate(ordered)
            if not x.get("completed_at") and int(x.get("last_read_page") or 0) > 0
        ]
        book_has_progress = bool(completed_indices or in_prog_indices)

        # Primary active in-progress chapter (latest opened_at if available, else furthest started chapter)
        primary_in_prog: int | None = None
        if in_prog_indices:
            primary_in_prog = max(
                in_prog_indices,
                key=lambda i: (str(ordered[i].get("opened_at") or ""), i),
            )

        # First sequential unread chapter after latest completed chapter (or earliest unread if none after)
        next_seq_idx: int | None = None
        if not in_prog_indices:
            if completed_indices:
                last_comp = max(completed_indices)
                after = [i for i in range(last_comp + 1, len(ordered)) if not ordered[i].get("completed_at")]
                if after:
                    next_seq_idx = after[0]
                else:
                    earlier = [i for i in range(len(ordered)) if not ordered[i].get("completed_at")]
                    next_seq_idx = earlier[0] if earlier else None
            else:
                unread_all = [i for i in range(len(ordered)) if not ordered[i].get("completed_at")]
                next_seq_idx = unread_all[0] if unread_all else None

        frontier_pos = primary_in_prog if primary_in_prog is not None else next_seq_idx

        unread_ahead_counter = 0
        for i, ch in enumerate(ordered):
            ch["_prog_annotated"] = True
            ch["_book_has_progress"] = book_has_progress
            if ch.get("completed_at"):
                ch["_prog_state"] = "completed"
                ch["_steps_ahead"] = 0
                ch["_is_frontier"] = False
            elif i == primary_in_prog:
                ch["_prog_state"] = "in_progress"
                ch["_steps_ahead"] = 0
                ch["_is_frontier"] = True
            elif i in in_prog_indices:
                ch["_prog_state"] = "in_progress"
                ch["_steps_ahead"] = 0
                ch["_is_frontier"] = False
            elif frontier_pos is not None and i == frontier_pos:
                ch["_prog_state"] = "next_sequential" if book_has_progress else "book_opener"
                ch["_steps_ahead"] = 0
                ch["_is_frontier"] = True
            elif frontier_pos is not None and i < frontier_pos:
                ch["_prog_state"] = "skipped_earlier"
                ch["_steps_ahead"] = 0
                ch["_is_frontier"] = False
            else:
                unread_ahead_counter += 1
                ch["_prog_state"] = "later_jump"
                ch["_steps_ahead"] = unread_ahead_counter
                ch["_is_frontier"] = False

    for c in copied:
        c.pop("_orig_pos", None)
    return copied


def is_excluded(
    candidate: dict[str, Any],
    parsed: dict[str, Any],
    *,
    include_load_bounds: bool = True,
) -> bool:
    """Return True if candidate violates explicit negative topic, book, shelf, or cognitive-load exclusions."""
    if not parsed.get("has_exclusions"):
        return False

    hay_text = " ".join(
        str(candidate.get(k) or "")
        for k in ("book_title", "title", "author", "snippet")
    ).casefold()

    # Protect titles/snippets that literally contain the negated phrase (e.g. "without friction", "avoiding distraction")
    for raw_phrase in parsed.get("raw_neg_phrases") or ():
        if raw_phrase and raw_phrase in hay_text:
            return False

    shelf = str(candidate.get("shelf") or "")
    if shelf and shelf in (parsed.get("excluded_shelves") or ()):
        return True

    for phrase in parsed.get("excluded_phrases") or ():
        if phrase and phrase in hay_text:
            return True

    cand_toks = set(_raw_tokens(hay_text))
    excl_terms: set[str] = parsed.get("excluded_terms") or set()
    if cand_toks & excl_terms:
        return True

    excl_stems: set[str] = parsed.get("excluded_stems") or set()
    if excl_stems:
        cand_stems = {_stem(t) for t in cand_toks if len(t) >= 4}
        if cand_stems & excl_stems:
            return True

    if include_load_bounds:
        load = float(candidate.get("cognitive_load") or 1.5)
        max_cap = parsed.get("max_load_cap")
        if max_cap is not None and load > max_cap:
            return True
        min_floor = parsed.get("min_load_floor")
        if min_floor is not None and load < min_floor:
            return True

    return False


def filter_exclusions(
    candidates: list[dict[str, Any]],
    parsed: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Filter out excluded candidates.

    Hard topic/book/shelf exclusions are always enforced strictly (even if 0 remain).
    Soft load caps fall back to non-topic-excluded candidates only if every book on the shelf exceeds the load cap.
    Returns (surviving_candidates, emptied_by_exclusion).
    """
    if not candidates or not parsed.get("has_exclusions"):
        return candidates, False

    strict = [c for c in candidates if not is_excluded(c, parsed, include_load_bounds=True)]
    if strict:
        return strict, False

    # Check if topic/shelf exclusions left anything when load bounds are relaxed
    topic_clean = [c for c in candidates if not is_excluded(c, parsed, include_load_bounds=False)]
    if topic_clean:
        return topic_clean, False

    return [], True


def _genre_mismatch(chapter, parsed):
    topics = set(parsed["topic_tokens"])
    if not topics.intersection({"fiction", "novels", "novel", "story", "stories"}):
        return False
    if chapter.get("shelf") == "languages":
        return not parsed["language_cues"] and not topics.intersection(_SHELF_SYNONYMS["languages"])
    return bool(topics.intersection({"fiction", "novel", "novels"}) and
                re.search(r"\b(?:autobiography|biography|memoirs?)\b", chapter["book_title"], re.I))


def _score_candidate_components(
    candidates: list[dict[str, Any]],
    parsed: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compute interpretable topic, progression, mood, and quality components for each candidate."""
    if not candidates:
        return []
    annotated = (
        candidates
        if all(c.get("_prog_annotated") for c in candidates)
        else annotate_progression(candidates)
    )

    topic_tokens: list[str] = parsed["topic_tokens"]
    topic_stems: set[str] = parsed["topic_stems"]
    topic_bigrams: list[tuple[str, str]] = parsed["topic_bigrams"]

    # Document frequency across candidate pool for discriminative IDF weighting
    n_docs = len(annotated)
    doc_feats: list[dict[str, Any]] = []
    df_tok: dict[str, int] = {}
    df_stem: dict[str, int] = {}

    for c in annotated:
        ch_title_l = str(c.get("title") or "").casefold()
        snip_l = str(c.get("snippet") or "").casefold()
        book_l = f"{c.get('book_title') or ''} {c.get('author') or ''}".casefold()
        shelf_l = str(c.get("shelf") or "").casefold()

        ch_toks = set(_raw_tokens(ch_title_l))
        snip_toks = set(_raw_tokens(snip_l))
        book_toks = set(_raw_tokens(book_l))
        shelf_toks = set(_raw_tokens(shelf_l.replace("_", " ")))

        ch_stems = {_stem(t) for t in ch_toks if len(t) >= 4}
        snip_stems = {_stem(t) for t in snip_toks if len(t) >= 4}
        book_stems = {_stem(t) for t in book_toks if len(t) >= 4}

        all_toks = ch_toks | snip_toks | book_toks | shelf_toks
        all_stems = ch_stems | snip_stems | book_stems

        for t in topic_tokens:
            if t in all_toks:
                df_tok[t] = df_tok.get(t, 0) + 1
        for st in topic_stems:
            if st in all_stems:
                df_stem[st] = df_stem.get(st, 0) + 1

        doc_feats.append(
            {
                "cand": c,
                "ch_title_l": ch_title_l,
                "snip_l": snip_l,
                "book_l": book_l,
                "shelf": shelf_l,
                "ch_toks": ch_toks,
                "snip_toks": snip_toks,
                "book_toks": book_toks,
                "shelf_toks": shelf_toks,
                "ch_stems": ch_stems,
                "snip_stems": snip_stems,
                "book_stems": book_stems,
                "all_toks": all_toks,
            }
        )

    def _idf_tok(t: str) -> float:
        return 1.0 + math.log((n_docs + 1.0) / (df_tok.get(t, 0) + 1.0))

    def _idf_stem(st: str) -> float:
        return 1.0 + math.log((n_docs + 1.0) / (df_stem.get(st, 0) + 1.0))

    # Pass 1: Topic matching (split into distinct chapter-specific subtopic vs book/author/shelf-level)
    for feat in doc_feats:
        c = feat["cand"]
        ch_spec = 0.0
        book_dom = 0.0
        matched_terms: list[str] = []
        distinct_subtopic_tokens = 0

        for t in topic_tokens:
            st = _stem(t) if len(t) >= 4 else ""
            w_idf = _idf_tok(t)
            st_idf = _idf_stem(st) if st else w_idf
            hit_this_tok = False

            in_book_meta = (t in feat["book_toks"]) or bool(st and st in feat["book_stems"])
            if not in_book_meta and t not in feat["shelf_toks"]:
                distinct_subtopic_tokens += 1

            # Book / author / shelf fields
            if t in feat["book_toks"]:
                book_dom += 2.6 * w_idf
                hit_this_tok = True
            elif st and st in feat["book_stems"]:
                book_dom += 2.0 * st_idf
                hit_this_tok = True
            elif t in feat["shelf_toks"]:
                book_dom += 1.2 * w_idf
                hit_this_tok = True

            # Chapter-specific fields (ONLY tokens NOT already explained by this book's own title/author
            # count as chapter-specific subtopic evidence to jump past unread earlier chapters!)
            if not in_book_meta:
                if t in feat["ch_toks"]:
                    ch_spec += 3.6 * w_idf
                    hit_this_tok = True
                elif st and st in feat["ch_stems"]:
                    ch_spec += 2.7 * st_idf
                    hit_this_tok = True

                if t in feat["snip_toks"]:
                    ch_spec += 1.6 * w_idf
                    hit_this_tok = True
                elif st and st in feat["snip_stems"]:
                    ch_spec += 1.2 * st_idf
                    hit_this_tok = True

            # Concept expansion fallback (e.g., "stoicism" -> Marcus Aurelius / Meditations, "vienna" -> Wien)
            if not hit_this_tok and t in _CONCEPT_EXPANSIONS:
                exp_set = _CONCEPT_EXPANSIONS[t]
                if not in_book_meta and ((feat["ch_toks"] | feat["snip_toks"]) & exp_set) and not (feat["book_toks"] & exp_set):
                    ch_spec += 2.2
                    hit_this_tok = True
                elif feat["all_toks"] & exp_set:
                    book_dom += 2.0
                    hit_this_tok = True

            if hit_this_tok:
                matched_terms.append(t)

        # Bigram phrase bonus (only distinct non-book-title phrases count toward ch_spec)
        for w1, w2 in topic_bigrams:
            phrase = f"{w1} {w2}"
            in_book_phrase = phrase in feat["book_l"]
            if in_book_phrase:
                book_dom += 2.8
            else:
                if phrase in feat["ch_title_l"]:
                    ch_spec += 3.8
                elif phrase in feat["snip_l"]:
                    ch_spec += 2.2

        # Shelf & foreign-language script/marker affinity
        shelf = feat["shelf"]
        if shelf in parsed["shelf_affinities"]:
            book_dom += parsed["shelf_affinities"][shelf]
        if "german" in parsed["language_cues"]:
            de_hits = len(feat["all_toks"] & _GERMAN_MARKERS)
            if shelf == "languages" and de_hits >= 1:
                book_dom += 4.2 + min(2.0, 0.4 * de_hits)
                if "german" not in matched_terms:
                    matched_terms.append("german")
            elif de_hits >= 2:
                book_dom += 2.8
        if "french" in parsed["language_cues"] and shelf == "languages":
            if feat["all_toks"] & {"français", "boulangerie", "gare", "dialogues", "quotidien", "livre"}:
                book_dom += 4.2
                if "french" not in matched_terms:
                    matched_terms.append("french")

        if c.get("matched_phrase"):
            # A rare multi-word concept should beat scattered individual words.
            # One incidental bigram in a long request is much weaker evidence.
            n = len(c["matched_phrase"].split())
            ch_spec += 12.0 * n * n / max(n, len(topic_tokens))
        if _genre_mismatch(c, parsed):
            book_dom -= 12.0
        feat["ch_spec"] = ch_spec
        feat["book_dom"] = book_dom
        feat["has_distinct_subtopic"] = distinct_subtopic_tokens > 0
        feat["matched_terms"] = matched_terms

    # Compute frontier chapter's chapter-specific score per book so we know when a later chapter has real subtopic gain
    frontier_spec_by_book: dict[str, float] = {}
    for feat in doc_feats:
        c = feat["cand"]
        bkey = str(c.get("book_id") or c.get("book_title") or c.get("id"))
        if c.get("_is_frontier"):
            frontier_spec_by_book[bkey] = max(frontier_spec_by_book.get(bkey, 0.0), feat["ch_spec"])

    # Pass 2: Combine topic, progression, mood, exclusions, and quality
    results: list[dict[str, Any]] = []
    mood = parsed["mood"]
    budget_min = parsed["budget_minutes"]

    for feat in doc_feats:
        c = feat["cand"]
        bkey = str(c.get("book_id") or c.get("book_title") or c.get("id"))
        frontier_spec = frontier_spec_by_book.get(bkey, 0.0)
        specific_gain = max(0.0, feat["ch_spec"] - frontier_spec)

        prog_state = str(c.get("_prog_state") or "book_opener")
        steps_ahead = int(c.get("_steps_ahead") or 0)
        load = float(c.get("cognitive_load") or 1.5)

        # Progression score
        prog_score = 0.0
        if parsed["wants_review"]:
            if c.get("completed_at"):
                prog_score += 2.4
                if c.get("next_review_at"):
                    prog_score += 0.6
            else:
                prog_score -= 0.4
        else:
            if prog_state == "in_progress":
                if mood == "light" and load > 2.0 and not parsed["wants_continue"] and feat["ch_spec"] + feat["book_dom"] == 0:
                    prog_score += 0.4
                elif mood == "deep" and load < 1.4 and not parsed["wants_continue"] and feat["ch_spec"] + feat["book_dom"] == 0:
                    prog_score += 0.5
                elif parsed["wants_continue"] or not parsed["has_topic_query"]:
                    prog_score += 3.8
                else:
                    prog_score += 2.2
            elif prog_state == "next_sequential":
                prog_score += 2.5 if (parsed["wants_continue"] or c.get("_book_has_progress")) else 1.6
            elif prog_state == "book_opener":
                prog_score += 1.2
            elif prog_state == "skipped_earlier":
                prog_score += 0.35
            elif prog_state == "later_jump":
                prog_score -= 2.0 + 0.42 * min(steps_ahead, 6)
            elif prog_state == "completed":
                prog_score -= 3.5

        # Mood & cognitive energy score
        mood_score = 0.0
        shelf = feat["shelf"]
        if mood == "light":
            if load <= 1.85:
                mood_score += 2.5 * (2.0 - load)
            else:
                mood_score -= 1.85 * (load - 1.85)
            if not parsed["has_topic_query"] and shelf in ("fiction_narrative", "languages", "philosophy_mind"):
                mood_score += 0.45
        elif mood == "deep":
            if load >= 1.95:
                mood_score += 1.7 + 0.55 * min(load - 1.95, 2.0)
            else:
                mood_score -= 1.2 * (1.8 - load)
            if not parsed["has_topic_query"] and shelf in ("cs_ml", "math_eng", "academic_paper"):
                mood_score += 0.45
        elif mood == "reflective":
            if shelf == "philosophy_mind":
                mood_score += 2.1
            if 1.0 <= load <= 1.9:
                mood_score += 0.75
            elif load > 2.5:
                mood_score -= 0.9

        # Quality & finishability tie-breakers: readable digital/OCRed books lead over unrescued 0-text scans
        qual_score = 0.0
        if c.get("needs_ocr") and not c.get("ocr_done"):
            qual_score -= 1.5

        est_min = int(c.get("est_min") or 10)
        if (parsed["wants_short_chapter"] or budget_min is not None) and est_min <= (budget_min or 15):
            qual_score += 0.35

        excluded = is_excluded(c, parsed, include_load_bounds=True)
        excl_penalty = -60.0 if excluded else 0.0

        total_score = feat["ch_spec"] + feat["book_dom"] + prog_score + mood_score + qual_score + excl_penalty
        results.append(
            {
                "id": c["id"],
                "cand": c,
                "total_score": total_score,
                "ch_spec": feat["ch_spec"],
                "book_dom": feat["book_dom"],
                "specific_gain": specific_gain,
                "has_distinct_subtopic": feat["has_distinct_subtopic"],
                "prog_score": prog_score,
                "mood_score": mood_score,
                "excluded": excluded,
                "matched_terms": feat["matched_terms"],
            }
        )

    return results


def rank_candidates_offline(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    parsed: dict[str, Any] | None = None,
) -> list[tuple[str, float]]:
    """Deterministic progression-, mood-, topic-, and exclusion-aware offline chapter ranker."""
    if not candidates:
        return []
    p = parsed or parse_intent(query)
    scored = _score_candidate_components(candidates, p)
    scored.sort(
        key=lambda item: (
            item["total_score"],
            1 if item["cand"].get("_is_frontier") else 0,
            -int(item["cand"].get("idx") or 0),
        ),
        reverse=True,
    )

    # Smooth positive weights for normalized match_prob output
    top_raw = scored[0]["total_score"]
    weights: list[tuple[str, float]] = []
    for item in scored:
        if item["excluded"]:
            w = 1e-5
        else:
            # Shift relative to floor while preserving clear separation for strong matches
            shifted = max(0.08, item["total_score"] - min(0.0, top_raw) + 2.6)
            w = shifted
        weights.append((item["id"], w))

    denom = sum(w for _, w in weights[:16]) or 1.0
    return [(cid, round(min(1.0, w / denom), 4)) for cid, w in weights]


def select_prism_pool(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    max_minutes: int | None,
    wpm: int = WORDS_PER_MINUTE,
    shelf_paces: dict[str, int] | None = None,
    limit: int = 180,
    parsed: dict[str, Any] | None = None,
    page_words_cache: dict[str, dict[int, int]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build up to `limit` fitted sitting candidates for Sarvam Prism with topic priority + book diversity."""
    if not candidates:
        return {}
    p = parsed or parse_intent(query, max_minutes=max_minutes)
    scored = _score_candidate_components(candidates, p)
    by_id_score = {item["id"]: item for item in scored}

    # Priority 1: Top global topic matches (so Chapter 12 of a 15-chapter book is never dropped by the 180 cap!)
    ordered_ids: list[str] = []
    seen_ids: set[str] = set()

    topic_hits = [
        item for item in sorted(scored, key=lambda x: x["total_score"], reverse=True)
        if (item["ch_spec"] + item["book_dom"]) > 0 and not item["excluded"]
    ]
    for item in topic_hits[:60]:
        ordered_ids.append(item["id"])
        seen_ids.add(item["id"])

    # Priority 2: Round-robin across books, ordered within each book by (is_frontier, local_score, idx)
    by_book: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        bkey = str(c.get("book_id") or c.get("book_title") or c.get("id"))
        by_book.setdefault(bkey, []).append(c)

    for bkey, group in by_book.items():
        group.sort(
            key=lambda c: (
                not bool(c.get("_is_frontier")),
                -by_id_score[c["id"]]["total_score"],
                int(c.get("idx") or 0),
            )
        )

    round_idx = 0
    book_keys = sorted(by_book.keys())
    while True:
        added = False
        for bkey in book_keys:
            grp = by_book[bkey]
            if round_idx < len(grp):
                cid = grp[round_idx]["id"]
                if cid not in seen_ids:
                    ordered_ids.append(cid)
                    seen_ids.add(cid)
                added = True
        if not added:
            break
        round_idx += 1

    cand_by_id = {c["id"]: c for c in candidates}
    fitted_pool: dict[str, dict[str, Any]] = {}
    cache = page_words_cache if page_words_cache is not None else {}

    for cid in ordered_ids:
        pace = (shelf_paces or {}).get(cand_by_id[cid].get("shelf"), wpm)
        fit = fit_sitting(cand_by_id[cid], max_minutes, pace, page_words_cache=cache)
        if fit is not None:
            fitted_pool[cid] = fit
            if len(fitted_pool) >= limit:
                break

    return fitted_pool


def _progression_badge(c: dict[str, Any]) -> str:
    state = str(c.get("_prog_state") or "")
    idx = int(c.get("idx") or 1)
    ch_start = int(c.get("chapter_start_page") or c.get("start_page") or 1)
    sit_start = int(c.get("start_page") or ch_start)
    steps = int(c.get("_steps_ahead") or 0)

    if state == "in_progress" or (not c.get("completed_at") and sit_start > ch_start):
        return f"IN-PROGRESS resume p.{sit_start}"
    if state == "next_sequential":
        return f"NEXT UNREAD Ch.{idx}"
    if state == "book_opener":
        return f"BOOK START Ch.{idx}"
    if state == "completed":
        return f"COMPLETED Ch.{idx}"
    if state == "later_jump" and steps >= 1:
        return f"LATER Ch.{idx} (skips {steps} unread)"
    return f"Ch.{idx}"


def build_prism_ranking_request(
    reader_intent: str,
    pool: list[dict[str, Any]],
    shelf_labels: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Construct state and single-pass choice question for Sarvam Prism with sitting & progression context."""
    labels = shelf_labels or {}
    annotated = pool if all(c.get("_prog_annotated") for c in pool) else annotate_progression(pool)
    parsed = parse_intent(reader_intent)

    criteria: dict[str, str] = {}
    for c in annotated[:200]:
        shelf = str(c.get("shelf") or "")
        shelf_lbl = labels.get(shelf, shelf)
        load = float(c.get("cognitive_load") or 1.5)
        badge = _progression_badge(c)
        sp = int(c.get("start_page") or 1)
        ep = int(c.get("end_page") or sp)
        csp = int(c.get("chapter_start_page") or sp)
        cep = int(c.get("chapter_end_page") or ep)
        est = int(c.get("est_min") or 5)
        if (sp, ep) != (csp, cep):
            range_txt = f"sitting pp.{sp}-{ep} of {csp}-{cep}, ~{est}m"
        else:
            range_txt = f"pp.{sp}-{ep}, ~{est}m"
        author = f" by {str(c['author'])[:24]}" if c.get("author") else ""
        snip = f": {str(c['snippet'])[:120]}" if c.get("snippet") else ""
        if c.get("matched_page", ep + 1) <= ep:
            snip = f"contains '{c['matched_phrase']}' on p.{c['matched_page']} " + snip
        criteria[c["id"]] = (
            f"[{badge}] {str(c['book_title'])[:38]}{author} ({shelf_lbl}, load {load:.1f}/4) — "
            f"{str(c['title'])[:52]} ({range_txt}){snip}"
        )

    state: dict[str, Any] = {"reader_request": reader_intent}
    if parsed["constraints_summary"]:
        state["parsed_constraints"] = parsed["constraints_summary"]

    questions = {
        "best_chapter": {
            "type": "choice",
            "instructions": (
                "Pick the single best chapter sitting from the reader's books that fits their requested topic, "
                "exclusions (never choose an excluded topic, book, or shelf), mood/cognitive energy, and available time. "
                "Respect reading progression: prefer resuming an IN-PROGRESS chapter or starting at NEXT UNREAD / BOOK START "
                "rather than jumping into a LATER chapter, unless the reader specifically asks for that later chapter's topic."
            ),
            "criteria": criteria,
        }
    }
    return state, questions


def calibrate_prism_probabilities(
    reader_intent: str,
    pool: list[dict[str, Any]],
    probs: dict[str, Any],
    choice: str | None = None,
) -> list[tuple[str, float]]:
    """Fuse Sarvam Prism semantic choice probabilities with hard exclusions and progression priors."""
    if not pool:
        return []
    annotated = pool if all(c.get("_prog_annotated") for c in pool) else annotate_progression(pool)
    parsed = parse_intent(reader_intent)
    scored = _score_candidate_components(annotated, parsed)
    by_id = {item["id"]: item for item in scored}

    if not probs:
        if choice and choice in by_id:
            probs = {choice: 0.85}
        else:
            return rank_candidates_offline(reader_intent, annotated, parsed=parsed)

    any_non_excluded = any(not item["excluded"] for item in scored)
    adjusted: list[tuple[str, float]] = []

    for c in annotated:
        cid = c["id"]
        item = by_id[cid]
        p = max(1e-6, float(probs.get(cid, 0.0)))

        if _genre_mismatch(c, parsed):
            p *= 0.06
        if c.get("matched_page", c["end_page"] + 1) <= c["end_page"]:
            n = len(c["matched_phrase"].split())
            p += 0.35 * n * n / max(n, len(parsed["topic_tokens"]))
        if item["excluded"] and any_non_excluded:
            p *= 1e-5
        else:
            state = str(c.get("_prog_state") or "")
            steps = int(c.get("_steps_ahead") or 0)
            spec_gain = float(item["specific_gain"])

            if not parsed["wants_review"]:
                if state == "in_progress":
                    p *= 1.45 if (parsed["wants_continue"] or not parsed["has_topic_query"]) else 1.18
                elif state == "next_sequential":
                    p *= 1.28 if (parsed["wants_continue"] or not parsed["has_topic_query"]) else 1.14
                elif state == "book_opener":
                    p *= 1.15 if not parsed["has_topic_query"] else 1.08
                elif state == "later_jump" and steps >= 1:
                    if not parsed["has_topic_query"] or parsed["wants_continue"] or not item["has_distinct_subtopic"]:
                        # Pure mood/time/continue OR pure book-title/author query with zero subtopic words outside book title:
                        # never jump past unread chapters of that book!
                        p *= 0.16 ** min(steps, 4)
                    elif spec_gain == 0.0:
                        # Subtopic tokens present, zero lexical chapter gain: break near-ties toward frontier,
                        # while allowing a decisive semantic Prism lead (e.g. 0.75 vs 0.10) to survive!
                        p *= max(0.45, 0.72 - 0.06 * min(steps, 4))

        adjusted.append((cid, p))

    adjusted.sort(
        key=lambda kv: (
            kv[1],
            by_id[kv[0]]["total_score"],
        ),
        reverse=True,
    )
    total = sum(v for _, v in adjusted) or 1.0
    return [(cid, round(v / total, 4)) for cid, v in adjusted]


def build_pick_reason(
    pick: dict[str, Any],
    parsed: dict[str, Any],
    *,
    max_minutes: int | None = None,
    wpm: int = WORDS_PER_MINUTE,
) -> str:
    """Generate a concise, source-truthful human explanation for why this sitting was recommended."""
    parts: list[str] = []

    idx = int(pick.get("idx") or 1)
    sp = int(pick.get("start_page") or 1)
    ep = int(pick.get("end_page") or sp)
    csp = int(pick.get("chapter_start_page") or sp)
    cep = int(pick.get("chapter_end_page") or ep)
    last_read = int(pick.get("last_read_page") or 0)
    prog_state = str(pick.get("_prog_state") or "")

    # 1. Progression / position rationale
    if parsed.get("wants_review") and pick.get("completed_at"):
        parts.append(f"Revisits completed Ch. {idx}")
    elif not pick.get("completed_at") and sp > csp:
        parts.append(f"Resumes Ch. {idx} from p. {sp}")
    elif not pick.get("completed_at") and last_read > 0 and sp == csp:
        parts.append(f"Continue from p. {sp}")
    elif prog_state == "next_sequential":
        parts.append(f"Next unread chapter (Ch. {idx})")
    elif prog_state == "book_opener" or idx == 1:
        parts.append(f"Starts book at Ch. {idx}")
    else:
        parts.append(f"Ch. {idx}")

    # 2. Topic / mood rationale
    scored = _score_candidate_components([pick], parsed)
    matched = scored[0]["matched_terms"] if scored else []
    if matched:
        shown = ", ".join(matched[:3])
        parts.append(f"matches {shown}")

    mood = parsed.get("mood")
    load = float(pick.get("cognitive_load") or 1.5)
    shelf = str(pick.get("shelf") or "")
    if mood == "light" and load <= 1.9:
        parts.append(f"light read (load {load:.1f}/4)")
    elif mood == "deep" and load >= 2.0:
        parts.append(f"deep technical focus (load {load:.1f}/4)")
    elif mood == "reflective" and shelf == "philosophy_mind":
        parts.append("reflective focus")

    # 3. Consecutive page sitting & pace summary
    n_pages = max(1, ep - sp + 1)
    est = int(pick.get("est_min") or 1)
    pg_lbl = f"p. {sp}" if sp == ep else f"pp. {sp}–{ep}"
    pace_note = f" at {wpm} wpm" if wpm != WORDS_PER_MINUTE else ""
    if sp == csp and ep == cep:
        parts.append(f"full chapter ({pg_lbl}, ~{est} min{pace_note})")
    elif ep == cep:
        parts.append(f"finishes chapter ({pg_lbl}, ~{est} min{pace_note})")
    else:
        unit = "page" if n_pages == 1 else "pages"
        parts.append(f"{n_pages} consecutive {unit} ({pg_lbl} of {csp}–{cep}, ~{est} min{pace_note})")

    return " · ".join(parts)


def strip_internal_fields(pick: dict[str, Any]) -> dict[str, Any]:
    """Remove private internal annotation keys and local filesystem paths before returning a pick."""
    for k in list(pick.keys()):
        if k == "book_path" or k.startswith("_"):
            pick.pop(k, None)
    return pick


def build_empty_reason(
    *,
    total_rows: int,
    emptied_by_exclusion: bool,
    max_minutes: int | None,
) -> str:
    if total_rows == 0:
        return "No readable chapters on this shelf."
    if emptied_by_exclusion:
        return "No chapters on this shelf match after applying your exclusions."
    if max_minutes is not None:
        return f"No whole page fits {max_minutes} min. Try a longer session."
    return "No readable chapters fit this request."


_NON_TOPICAL_MODIFIERS = (
    _LIGHT_TOKENS
    | _DEEP_TOKENS
    | _REFLECTIVE_TOKENS
    | _SHORT_TOKENS
    | {
        "quiet", "peaceful", "soothing", "warm", "slow", "comforting", "pleasant",
        "fun", "interesting", "engaging", "thoughtful", "serious", "focus",
        "study", "studying", "block", "practice", "practicing", "learn", "learning",
        "understand", "understanding", "intro", "introduction", "introductory",
        "basics", "basic", "overview", "beginner", "intermediate", "classic",
        "classical", "modern", "practical", "applied", "fundamental", "fundamentals",
        "essential", "essentials", "general", "essay", "essays", "textbook",
        "guide", "handbook", "manual", "notes", "piece", "article", "articles",
        "personal", "university", "college", "daily", "evening", "morning",
        "afternoon", "night", "weekend",
    }
)

_BROAD_GENRE_TOKENS = {
    "technical", "tech", "cs", "coding", "programming", "software",
    "computing", "computer", "systems", "engineering",
    "math", "maths", "mathematics", "mathematical", "quantitative",
    "language", "languages", "foreign", "bilingual", "graded", "vocab", "vocabulary", "grammar",
    "fiction", "novel", "novels", "story", "stories", "narrative",
    "literature", "literary", "prose", "tale", "tales", "fable", "memoir", "biography", "autobiography",
    "philosophy", "philosophical", "mind", "mindfulness", "wisdom",
    "reflection", "craft", "creativity", "creative", "thinking",
}


def should_abstain_topical(
    candidates: list[dict[str, Any]],
    parsed: dict[str, Any],
) -> bool:
    """Return True when the request names topical words that match nothing on the active shelf."""
    topical = parsed.get("topical_tokens") or []
    if not topical:
        return False
    if not candidates:
        return True

    scored = _score_candidate_components(candidates, parsed)
    active = [s for s in scored if not s["excluded"]]
    if not active:
        return False

    specific = set(parsed.get("specific_topic_tokens") or ())
    if specific:
        for s in active:
            if (set(s["matched_terms"]) & specific) or s["cand"].get("matched_phrase"):
                return False
        return True

    topical_set = set(topical)
    affinities = parsed.get("shelf_affinities") or {}
    for s in active:
        cand = s["cand"]
        shelf = str(cand.get("shelf") or "").casefold()
        if (
            (set(s["matched_terms"]) & topical_set)
            or cand.get("matched_phrase")
            or (shelf in affinities and not _genre_mismatch(cand, parsed))
        ):
            return False
    return True


def match_filtered_documents(
    filtered_docs: list[dict[str, Any]],
    parsed: dict[str, Any],
) -> list[dict[str, Any]]:
    """Find filtered-out documents that match the topical words of an abstained request."""
    target_tokens: list[str] = parsed.get("specific_topic_tokens") or parsed.get("topical_tokens") or []
    if not target_tokens or not filtered_docs:
        return []

    matches: list[dict[str, Any]] = []
    for doc in filtered_docs:
        if is_excluded(doc, parsed, include_load_bounds=False):
            continue
        head_text = f"{doc.get('title') or ''} {doc.get('filename') or ''} {doc.get('author') or ''}".casefold()
        body_text = f"{doc.get('front_digest') or ''} {doc.get('toc_json') or ''} {doc.get('chapter_text') or ''}".casefold()

        head_toks = set(_raw_tokens(head_text))
        head_stems = {_stem(t) for t in head_toks if len(t) >= 4}
        body_toks = set(_raw_tokens(body_text))
        body_stems = {_stem(t) for t in body_toks if len(t) >= 4}

        score = 0.0
        hit_terms: list[str] = []
        for t in target_tokens:
            st = _stem(t) if len(t) >= 4 else ""
            if t in head_toks or (st and st in head_stems):
                score += 3.0
                hit_terms.append(t)
            elif t in body_toks or (st and st in body_stems):
                score += 1.5
                hit_terms.append(t)

        if score > 0 and hit_terms:
            matches.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "filename": doc["filename"],
                    "filter_reason": doc.get("filter_reason") or "",
                    "matched_terms": hit_terms,
                    "_score": score,
                }
            )

    matches.sort(key=lambda m: (-m["_score"], str(m["title"]).casefold()))
    for m in matches:
        m.pop("_score", None)
    return matches


def build_abstention_reason(
    parsed: dict[str, Any],
    filtered_matches: list[dict[str, Any]] | None = None,
) -> str:
    """Build a plain, honest explanation when nothing on the active shelf matches the requested topic."""
    terms = (parsed.get("specific_topic_tokens") or parsed.get("topical_tokens") or [])[:4]
    if terms:
        base = f"Nothing on this shelf matches {', '.join(terms)}."
    else:
        base = "Nothing on this shelf matches that topic."

    fms = filtered_matches or []
    if len(fms) == 1:
        fm = fms[0]
        kind = f" ({fm['filter_reason'].lower()})" if fm.get("filter_reason") else ""
        return f"{base} A filtered document, “{fm['title']}”{kind}, matches — open filtered files to add it to your shelf."
    if len(fms) > 1:
        fm = fms[0]
        return (
            f"{base} {len(fms)} filtered documents match (including “{fm['title']}”) — "
            "open filtered files to add them to your shelf."
        )
    return base


def plan_to_finish(chapters, counts, minutes, wpm):
    """Estimate one sitting per day, stopping at a page break or chapter end."""
    sittings = 0
    longest = 0
    for ch in chapters:
        if ch["completed_at"]:
            continue
        if ch["end_page"] > len(counts):
            return None
        used = 0
        first = max(ch["start_page"], ch["last_read_page"] or 0)
        for page in range(first, ch["end_page"] + 1):
            cost = _cost_from_word_count(counts[page - 1], wpm)
            if not used or used + cost > minutes * wpm:
                sittings += 1
                used = 0
            used += cost
            longest = max(longest, math.ceil(cost / wpm))
    return {"sittings": sittings, "longest_page_min": longest}
