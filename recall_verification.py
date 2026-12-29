"""Bounded, source-grounded memory verification helpers for Folio recall & transfer."""
from __future__ import annotations

import difflib
import re
from typing import Any, Callable

import httpx
import pymupdf as fitz

import sarvam as sv

REFLOW_PLACEHOLDER_PREFIX = "_Scanned page"

STOPWORDS: frozenset[str] = frozenset(
    {
        "about", "above", "across", "after", "again", "against", "almost", "alone",
        "along", "already", "also", "although", "always", "among", "another", "around",
        "author", "because", "become", "becomes", "been", "before", "being", "below",
        "between", "book", "books", "both", "cannot", "chapter", "chapters", "concept",
        "concepts", "core", "could", "does", "doing", "done", "down", "during", "each",
        "earlier", "either", "enough", "even", "ever", "every", "explain", "explains",
        "explanation", "first", "from", "further", "general", "given", "going", "good",
        "great", "have", "having", "here", "herself", "himself", "however", "idea",
        "ideas", "important", "into", "itself", "just", "keep", "know", "large", "last",
        "later", "least", "less", "like", "likely", "little", "long", "made", "main",
        "make", "makes", "making", "many", "maybe", "means", "might", "more", "most",
        "mostly", "much", "must", "myself", "need", "neither", "never", "next", "none",
        "nothing", "often", "once", "only", "onto", "other", "others", "otherwise",
        "ours", "ourselves", "over", "page", "pages", "part", "passage", "people",
        "perhaps", "place", "point", "points", "possible", "rather", "read", "reader",
        "reading", "really", "remember", "remembered", "right", "same", "says", "second",
        "section", "seem", "seems", "seen", "several", "shall", "should", "show", "shows",
        "since", "small", "some", "someone", "something", "sometimes", "somewhere", "still",
        "such", "sure", "take", "takes", "tell", "text", "than", "that", "their", "theirs",
        "them", "themselves", "then", "there", "these", "they", "thing", "things", "think",
        "third", "this", "those", "though", "through", "throughout", "thus", "time", "times",
        "together", "toward", "towards", "true", "under", "until", "upon", "used", "uses",
        "using", "very", "want", "well", "were", "what", "whatever", "when", "whenever",
        "where", "whereas", "wherever", "whether", "which", "while", "whoever", "whole",
        "whom", "whose", "will", "with", "within", "without", "work", "works", "would",
        "your", "yours", "yourself",
    }
)

SHORT_STOPWORDS: frozenset[str] = frozenset(
    {
        "THE", "AND", "FOR", "NOT", "ARE", "BUT", "YOU", "ALL", "CAN", "HER", "WAS",
        "ONE", "OUR", "OUT", "DAY", "GET", "HAS", "HIM", "HIS", "HOW", "ITS", "MAY",
        "NEW", "NOW", "OLD", "SEE", "TWO", "WAY", "WHO", "DID", "LET", "PUT", "SAY",
        "SHE", "TOO", "USE", "END", "TOP", "LOW", "BIG", "YES", "NO", "OR", "IN",
        "ON", "AT", "TO", "OF", "BY", "AS", "IS", "IT", "BE", "DO", "GO", "IF",
        "SO", "UP", "WE", "HE", "ME", "MY", "AN", "PAGE", "CHAPTER",
    }
)


def resolve_recall_range(
    chapter: dict[str, Any],
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[int, int]:
    """Validate and return (start_page, end_page) strictly bounded to the chapter."""
    ch_start = int(chapter["start_page"])
    ch_end = int(chapter["end_page"])
    if isinstance(start_page, bool) or isinstance(end_page, bool):
        raise ValueError("Recall start_page and end_page must be integers.")
    first = ch_start if start_page is None else int(start_page)
    last = ch_end if end_page is None else int(end_page)
    if not (ch_start <= first <= last <= ch_end):
        raise ValueError(
            f"Recall page range ({first}-{last}) must stay within chapter pages ({ch_start}-{ch_end})."
        )
    return first, last


def scope_chapter_to_recall(chapter: dict[str, Any], rec: Any) -> dict[str, Any]:
    """Return a copy of chapter bounded to the persisted recall page range when present."""
    scoped = dict(chapter)
    if rec is None:
        return scoped
    keys = rec.keys() if hasattr(rec, "keys") else ()
    raw_start = rec["start_page"] if "start_page" in keys else None
    raw_end = rec["end_page"] if "end_page" in keys else None
    if raw_start is None and raw_end is None:
        return scoped
    ch_start = int(chapter["start_page"])
    ch_end = int(chapter["end_page"])
    first = ch_start if raw_start is None else int(raw_start)
    last = ch_end if raw_end is None else int(raw_end)
    if ch_start <= first <= last <= ch_end:
        scoped["start_page"] = first
        scoped["end_page"] = last
    return scoped


def _ordered_lines(page: fitz.Page):
    """Read paired columns down the page between full-width headings (adapted from reading.py)."""
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    blocks = page.get_text("dict", flags=flags).get("blocks", [])
    lines = sorted(
        (line for block in blocks for line in block.get("lines", [])),
        key=lambda line: (line["bbox"][1], line["bbox"][0]),
    )
    mid = page.rect.width / 2.0
    band: list[dict[str, Any]] = []
    for line in [*lines, None]:
        if line and (line["bbox"][2] <= mid - 3 or line["bbox"][0] >= mid + 3):
            band.append(line)
            continue
        left = [ln for ln in band if ln["bbox"][0] < mid]
        right = [ln for ln in band if ln["bbox"][0] > mid]
        if (
            min(len(left), len(right)) >= 2
            and max(left[0]["bbox"][1], right[0]["bbox"][1])
            < min(left[-1]["bbox"][1], right[-1]["bbox"][1])
        ):
            yield from left
            yield from right
        else:
            yield from band
        band = []
        if line:
            yield line


def extract_page_paragraphs(page: fitz.Page, chapter_title: str = "") -> list[str]:
    """Join wrapped lines into clean paragraphs while stripping running headers/page numbers."""
    import library as _lib

    _, paras = _lib._extract_page_elements(page)
    title_fold = chapter_title.strip().casefold()
    result: list[str] = []
    for p in paras:
        one_line = " ".join(p.split()).strip()
        if not one_line:
            continue
        if not result and title_fold and one_line.casefold() == title_fold:
            continue
        result.append(one_line)
    if not result:
        raw = " ".join(_lib._STRIP_GLYPHS_RE.sub("", page.get_text("text")).split())
        if raw and not _lib._FOLIO_NUM_RE.fullmatch(raw):
            return [raw]
    return result


def extract_page_text(page: fitz.Page, chapter_title: str = "") -> str:
    """Return clean single-line normalized text for one digital PDF page."""
    return " ".join(extract_page_paragraphs(page, chapter_title)).strip()


def parse_reflow_pages(reflow_md: str) -> dict[int, str]:
    """Parse `### Page N` sections from cached Document AI / reflow Markdown, ignoring placeholders."""
    md = (reflow_md or "").strip()
    if not md or md.startswith(REFLOW_PLACEHOLDER_PREFIX):
        return {}
    chunks = re.split(r"(?m)^###\s+Page\s+(\d+)\s*$", md)
    pages: dict[int, str] = {}
    if len(chunks) >= 3:
        for i in range(1, len(chunks) - 1, 2):
            pno = int(chunks[i])
            body = " ".join(chunks[i + 1].split()).strip()
            if body and not body.startswith(REFLOW_PLACEHOLDER_PREFIX):
                pages[pno] = body
    return pages


def merge_reflow_pages(existing_md: str, new_pages: dict[int, str]) -> str:
    """Merge newly OCR'd page texts into existing `### Page N` Markdown without losing prior pages."""
    merged = parse_reflow_pages(existing_md)
    for pno, txt in new_pages.items():
        clean = txt.strip()
        if clean and not clean.startswith(REFLOW_PLACEHOLDER_PREFIX):
            merged[int(pno)] = clean
    return "\n\n".join(f"### Page {p}\n\n{body}" for p, body in sorted(merged.items()))


def sample_page_numbers(start_page: int, end_page: int, max_pages: int = 12) -> list[int]:
    """Pick up to `max_pages` evenly spaced pages spanning [start_page, end_page], always including both ends."""
    if end_page < start_page:
        return []
    span = end_page - start_page + 1
    limit = max(1, int(max_pages))
    if span <= limit:
        return list(range(start_page, end_page + 1))
    if limit == 1:
        return [start_page]
    steps = limit - 1
    nums = [start_page + round((end_page - start_page) * i / steps) for i in range(steps + 1)]
    return list(dict.fromkeys(nums))


def format_tagged_pages(page_texts: dict[int, str], char_budget: int = 4800) -> str:
    """Distribute `char_budget` evenly across all sampled pages so late pages survive model truncation."""
    items = [(pno, " ".join(txt.split()).strip()) for pno, txt in sorted(page_texts.items()) if txt and txt.strip()]
    if not items:
        return ""
    n_pages = len(items)
    sep_overhead = 2 * max(0, n_pages - 1)
    parts: list[str] = []
    for pno, text in items:
        prefix = f"[Page {pno}] "
        size = max(160, (char_budget - sep_overhead) // n_pages - len(prefix))
        if len(text) > size:
            half = max(60, (size - 3) // 2)
            head = text[:half].rsplit(" ", 1)[0] or text[:half]
            tail = text[-half:].split(" ", 1)[-1] or text[-half:]
            text = f"{head} … {tail}"
        parts.append(prefix + text)
    return "\n\n".join(parts)


def extract_chapter_text_tagged(
    chapter: dict[str, Any],
    max_pages: int = 12,
    char_budget: int = 4800,
) -> str:
    """Extract evenly-sampled, budget-balanced [Page N] text strictly bounded to [start_page, end_page]."""
    start_p = int(chapter["start_page"])
    end_p = int(chapter["end_page"])
    if end_p < start_p:
        return ""
    reflow_pages = parse_reflow_pages(chapter.get("reflow_md") or "")
    title = str(chapter.get("title") or "")
    texts: dict[int, str] = {}

    book_path = chapter.get("book_path")
    if book_path:
        try:
            with fitz.open(book_path) as doc:
                bounded_end = min(end_p, len(doc))
                if bounded_end >= start_p:
                    for p in sample_page_numbers(start_p, bounded_end, max_pages=max_pages):
                        txt = extract_page_text(doc[p - 1], title)
                        if not txt:
                            txt = reflow_pages.get(p, "")
                        if txt:
                            texts[p] = txt
        except Exception:
            pass

    if not texts and reflow_pages:
        scoped_reflow = {p: body for p, body in reflow_pages.items() if start_p <= p <= end_p}
        if scoped_reflow:
            avail = sorted(scoped_reflow)
            if len(avail) > max_pages and max_pages > 1:
                steps = max_pages - 1
                picked_idx = list(dict.fromkeys(round((len(avail) - 1) * i / steps) for i in range(steps + 1)))
                avail = [avail[i] for i in picked_idx]
            texts = {p: scoped_reflow[p] for p in avail}

    return format_tagged_pages(texts, char_budget=char_budget)


async def build_recall_excerpt(
    chapter: dict[str, Any],
    sarvam: sv.SarvamClient | None = None,
    max_pages: int = 10,
    char_budget: int = 4800,
) -> tuple[str, dict[int, str], dict[int, str]]:
    """Build a bounded, late-page-inclusive recall excerpt, lazily OCR-ing ONLY missing scanned pages in range."""
    start_p = int(chapter["start_page"])
    end_p = int(chapter["end_page"])
    reflow_pages = parse_reflow_pages(chapter.get("reflow_md") or "")
    title = str(chapter.get("title") or "")
    texts: dict[int, str] = {}
    ocr_updates: dict[int, str] = {}
    missing: list[int] = []
    sliced_bytes: bytes | None = None

    with fitz.open(chapter["book_path"]) as doc:
        bounded_end = min(end_p, len(doc))
        if bounded_end < start_p:
            raise ValueError("Recall page range exceeds PDF length.")
        numbers = sample_page_numbers(start_p, bounded_end, max_pages=max_pages)
        for p in numbers:
            pg = doc[p - 1]
            txt = extract_page_text(pg, title)
            if txt:
                texts[p] = txt
                continue
            cached = reflow_pages.get(p, "")
            if cached:
                texts[p] = cached
                continue
            if pg.get_images() or chapter.get("needs_ocr"):
                missing.append(p)

        if missing and sarvam:
            with fitz.open() as out:
                for p in missing:
                    out.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
                sliced_bytes = out.tobytes(deflate=True)

    if missing and sarvam and sliced_bytes is not None:
        async with httpx.AsyncClient(timeout=90.0) as http:
            parsed = await sarvam.parse_pdf_slice(http, sliced_bytes, f"recall_{chapter['id']}.pdf")
        raw_pages = parsed.get("pages") or []
        if len(raw_pages) == len(missing):
            for p, body in zip(missing, raw_pages):
                clean = " ".join(str(body or "").split()).strip()
                if clean:
                    texts[p] = clean
                    ocr_updates[p] = clean
        elif len(missing) == 1 and str(parsed.get("markdown") or "").strip():
            clean = " ".join(str(parsed["markdown"]).split()).strip()
            texts[missing[0]] = clean
            ocr_updates[missing[0]] = clean
        else:
            raise sv.SarvamAPIError("Could not match scanned text to its original pages.")

    tagged = format_tagged_pages(texts, char_budget=char_budget)
    if not tagged:
        raise ValueError(
            "No readable text on these pages. Scanned pages need Document AI (SARVAM_API_KEY) for recall."
        )
    return tagged, texts, ocr_updates


def _normalize_match_text(text: str) -> str:
    """Normalize typography and whitespace for strict quote verification."""
    s = (text or "").replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = s.replace("\u2014", "-").replace("\u2013", "-").replace("\u00ad", "")
    return " ".join(s.split()).strip().casefold()


def _split_sentences(full_text: str) -> list[str]:
    return [
        re.sub(r"^[A-Z0-9\s\-]{12,80}\s+(?=[A-Z][a-z])", "", s).strip()
        for s in re.split(r"(?<=[.!?])\s+", full_text)
        if len(s.strip()) >= 24
    ]


_POLARITY_WORDS: frozenset[str] = frozenset({"no", "not", "nor", "never", "none", "only", "without", "always"})


def _strip_punct(norm_text: str) -> str:
    return " ".join(re.findall(r"\w+", norm_text))


def _score_quote_against_candidate(
    norm_q: str,
    q_all: list[str],
    q_content: set[str],
    q_bigrams: set[tuple[str, str]],
    candidate: str,
) -> float:
    """Strict quote verifier: rejects invented/altered words, numbers, or polarity flips while allowing minor OCR typos."""
    norm_c = _normalize_match_text(candidate)
    if not norm_c:
        return 0.0
    if norm_q in norm_c:
        return 1.0
    plain_q = " ".join(q_all)
    plain_c = _strip_punct(norm_c)
    if plain_q and plain_q in plain_c:
        return 1.0
    if len(q_all) <= 4:
        return 0.0

    c_all = plain_c.split()
    c_set = set(c_all)
    c_content = set(re.findall(r"\w{3,}", norm_c))
    if not c_all or not c_content or not q_content:
        return 0.0

    # Every number and polarity word in the claimed quote must exist in the candidate
    for tok in q_all:
        if (tok.isdigit() or tok in _POLARITY_WORDS) and tok not in c_set:
            return 0.0

    # Every non-stopword domain word in the claimed quote must match exactly or within a minor OCR typo (>= 0.85)
    for tok in q_content:
        if tok in STOPWORDS or tok in c_set:
            continue
        if not any(difflib.SequenceMatcher(None, tok, ct).ratio() >= 0.85 for ct in c_content):
            return 0.0

    q_cov = len(q_content & c_content) / len(q_content)
    if q_cov < 0.85:
        return 0.0

    matched = sum(
        blk.size for blk in difflib.SequenceMatcher(None, q_all, c_all, autojunk=False).get_matching_blocks()
    )
    order_ratio = matched / len(q_all)
    if order_ratio < 0.82:
        return 0.0

    if q_bigrams:
        c_bigrams = set(zip(c_all, c_all[1:]))
        bigram_ratio = len(q_bigrams & c_bigrams) / len(q_bigrams)
        if bigram_ratio < 0.70:
            return 0.0
    else:
        bigram_ratio = 1.0

    return 0.40 * q_cov + 0.40 * order_ratio + 0.20 * bigram_ratio


def _extract_highlight_rects(pg: fitz.Page, best_sent: str) -> tuple[list[dict[str, float]], float]:
    """Locate tight normalized line highlight rects on a digital PDF page without spurious distant matches."""
    pw = float(pg.rect.width or 1.0)
    ph = float(pg.rect.height or 1.0)
    found_rects: list[fitz.Rect] = list(pg.search_for(best_sent))
    if not found_rects:
        words = best_sent.split()
        chunk_hits: list[fitz.Rect] = []
        for i in range(0, len(words), 4):
            chunk = " ".join(words[i : i + 5]).strip(".,;:()\"'")
            if len(chunk) >= 10:
                chunk_hits.extend(pg.search_for(chunk))
        if not chunk_hits and len(best_sent) >= 12:
            chunk_hits.extend(pg.search_for(best_sent[:36]))
        if chunk_hits:
            # Keep only the densest vertical band (<= 220pt) so repeated phrases elsewhere on the page aren't highlighted
            ys = sorted(r.y0 for r in chunk_hits)
            best_band: list[fitz.Rect] = []
            for y_anchor in ys:
                band = [r for r in chunk_hits if y_anchor - 10.0 <= r.y0 <= y_anchor + 220.0]
                if len(band) > len(best_band):
                    best_band = band
            found_rects = best_band

    by_line: dict[int, fitz.Rect] = {}
    for r in found_rects:
        ky = round(r.y0 / 6.0) * 6
        by_line[ky] = fitz.Rect(r) if ky not in by_line else (by_line[ky] | r)
    rects_out = [
        {
            "x": round(r.x0 / pw * 100.0, 2),
            "y": round(r.y0 / ph * 100.0, 2),
            "w": round((r.x1 - r.x0) / pw * 100.0, 2),
            "h": round((r.y1 - r.y0) / ph * 100.0, 2),
        }
        for _, r in sorted(by_line.items())
    ]
    focus_y = float(rects_out[0]["y"]) if rects_out else 15.0
    return rects_out, round(focus_y, 2)


def ground_quote_and_page(
    chapter: dict[str, Any],
    raw_quote: str,
    claimed_page: int,
) -> tuple[str, int, list[dict[str, float]], float]:
    """Verify quote strictly against bounded chapter pages [start_page..end_page] (digital or OCR).

    Rejects invented/scrambled quotes instead of fabricating highlights.
    On OCR-only pages, verifies verbatim against cached OCR text and returns rects=[] (no fabricated boxes).
    """
    start_p = int(chapter["start_page"])
    end_p = int(chapter["end_page"])
    safe_page = max(start_p, min(end_p, int(claimed_page or start_p)))
    clean_q = " ".join((raw_quote or "").split()).strip('"“”')
    if len(clean_q) < 12:
        return "", safe_page, [], 15.0

    norm_q = _normalize_match_text(clean_q)
    q_all = re.findall(r"\w+", norm_q)
    q_content = set(re.findall(r"\w{3,}", norm_q))
    if len(q_all) < 3 or not q_content:
        return "", safe_page, [], 15.0
    q_bigrams = set(zip(q_all, q_all[1:])) if len(q_all) >= 4 else set()

    reflow_pages = parse_reflow_pages(chapter.get("reflow_md") or "")
    title = str(chapter.get("title") or "")

    best_score = 0.0
    best_sent = ""
    best_page = safe_page
    best_is_ocr = False
    best_len = 10**9

    try:
        with fitz.open(chapter["book_path"]) as doc:
            bounded_end = min(end_p, len(doc))
            if bounded_end < start_p:
                return "", safe_page, [], 15.0
            search_pages = list(
                dict.fromkeys([p for p in (safe_page, *range(start_p, bounded_end + 1)) if start_p <= p <= bounded_end])
            )
            for p in search_pages:
                pdf_text = extract_page_text(doc[p - 1], title)
                is_ocr_page = False
                full = pdf_text
                if len(full) < 20:
                    ocr_text = reflow_pages.get(p, "")
                    if ocr_text:
                        full = ocr_text
                        is_ocr_page = True
                if not full:
                    continue

                sents = _split_sentences(full)
                candidates: list[str] = list(sents)
                if len(q_all) > 8 and len(sents) >= 2:
                    candidates.extend(f"{sents[i]} {sents[i + 1]}" for i in range(len(sents) - 1))

                # Fast exact-substring check on full page text first
                norm_full = _normalize_match_text(full)
                if norm_q in norm_full:
                    enclosing = next((s for s in sents if norm_q in _normalize_match_text(s)), "")
                    if not enclosing and len(sents) >= 2:
                        enclosing = next(
                            (f"{sents[i]} {sents[i + 1]}" for i in range(len(sents) - 1)
                             if norm_q in _normalize_match_text(f"{sents[i]} {sents[i + 1]}")),
                            "",
                        )
                    matched_text = enclosing or clean_q
                    best_score = 1.0
                    best_sent = matched_text
                    best_page = p
                    best_is_ocr = is_ocr_page
                    break

                for cand in candidates:
                    score = _score_quote_against_candidate(norm_q, q_all, q_content, q_bigrams, cand)
                    if score > best_score or (score == best_score and score > 0 and len(cand) < best_len):
                        best_score = score
                        best_sent = cand
                        best_page = p
                        best_is_ocr = is_ocr_page
                        best_len = len(cand)

            if best_score < 0.78 or not best_sent:
                return "", safe_page, [], 15.0

            best_sent = re.sub(r"\s+\d{1,4}$", "", best_sent).strip()
            if best_is_ocr:
                return best_sent, best_page, [], 15.0

            rects_out, focus_y = _extract_highlight_rects(doc[best_page - 1], best_sent)
            if not rects_out:
                # Digital page has text, yet quote could not be located on page coordinates -> refuse fake highlight
                return "", safe_page, [], 15.0
            return best_sent, best_page, rects_out, focus_y
    except Exception:
        return "", safe_page, [], 15.0


def quote_matches_tagged_page(tagged: str, page: int | None, quote: str) -> bool:
    """Verify whether an OCR-grounded quote appears strictly on the cited [Page N] inside tagged text."""
    if not tagged or not quote or not isinstance(page, int):
        return False
    norm_q = _normalize_match_text(quote)
    if len(norm_q) < 12:
        return False
    q_all = re.findall(r"\w+", norm_q)
    q_content = set(re.findall(r"\w{3,}", norm_q))
    q_bigrams = set(zip(q_all, q_all[1:])) if len(q_all) >= 4 else set()
    for p_str, body in re.findall(r"\[Page\s+(\d+)\]\s*([^\n]+)", tagged):
        if int(p_str) == page:
            if _score_quote_against_candidate(norm_q, q_all, q_content, q_bigrams, body) >= 0.78:
                return True
    return False


def extract_content_tokens(text: str) -> set[str]:
    """Extract Unicode content tokens minus stopwords plus short domain acronyms."""
    long_words = set(re.findall(r"[^\W\d_]{4,}", (text or "").casefold())) - STOPWORDS
    acronyms = {w.lower() for w in re.findall(r"\b[A-Z]{2,5}\b", text or "") if w not in SHORT_STOPWORDS}
    return long_words | acronyms


_MEMORY_STOP = set(
    "the and was were are but for from with that this then than they them their she her his him has had have "
    "not one what when where which who whom why how did does into onto out about there here been its our your you "
    "can could would will just very some something someone remember remembered recall forgot forget forgotten "
    "know knew think thought really".split()
)
_FORGOT_RE = re.compile(
    r"(?:\bforg[eo]t(?:ten)?\b|\b(?:do|did|could|can)(?: not|n['’]?t)\s+(?:remember|recall)\b|\bcan(?:not|['’]t)\s+(?:remember|recall)\b"
    r"|\bnot sure\b|\bno idea\b|याद नहीं|भूल)[^.!\n।]*|[^.!?\n।]*\?",
    re.I,
)


def memory_words(text: str) -> set[str]:
    """Words of three letters or more, lightly stemmed, for comparing a memory with a line."""
    out = set()
    for w in re.findall(r"[^\W\d_]{3,}", (text or "").casefold()):
        if w not in _MEMORY_STOP:
            out.add(re.sub(r"(?:ing|ed|es|s)$", "", w) if len(w) > 4 else w)
    return out


def forgotten_part(recall: str) -> str:
    """What the reader says they forgot or asks about, or an empty string."""
    return " ".join(m.group(0).strip() for m in _FORGOT_RE.finditer(recall or "")).strip()


def already_recalled(item: dict[str, Any], recall: str, nailed: list[str]) -> bool:
    """True when a line offered for revisiting is something the reader has just told us."""
    said = memory_words(_FORGOT_RE.sub(" ", recall or "")) | memory_words(" ".join(nailed))
    lead, line = memory_words(item.get("lead") or ""), memory_words(item.get("quote") or "")
    return bool(lead and lead <= said) or bool(line and len(line & said) / len(line) >= 0.6)


def only_what_was_said(nailed: list[str], recall: str) -> list[str]:
    """Drop praise for details the reader never gave. A note in another script cannot be checked word by word."""
    if re.search(r"[\u0900-\u0dff\u0600-\u06ff]", recall or ""):
        return nailed
    said = memory_words(_FORGOT_RE.sub(" ", recall or ""))
    return [n for n in nailed if len(memory_words(n) & said) * 2 > len(memory_words(n))]


def supported_sentences(recall: str, tagged: str) -> list[str]:
    """The reader's own sentences that one line of the source plainly supports. Used where the model gives no credit."""
    negated = re.compile(r"\b(?:not|never|no|nobody|nothing|without)\b|n['’]t\b", re.I)
    lines = [(s, memory_words(s)) for body in re.findall(r"\[Page\s+\d+\]\s*([^\n]+)", tagged) for s in _split_sentences(body)]
    out = []
    for part in re.split(r"(?<=[.!?।])\s+|\s*;\s*|,?\s+and\s+(?=the |he |she |they |[A-Z])", _FORGOT_RE.sub(" ", recall or "")):
        words = memory_words(part)
        if len(words) >= 2 and any(
            len(words & w) / len(words) >= 0.6 and bool(negated.search(part)) == bool(negated.search(s)) for s, w in lines
        ):
            out.append(part.strip(" .,"))
    return out[:6]


def credit(nailed: list[str], recall: str, tagged: str) -> list[str]:
    """Every supported detail the reader gave: the model's list, then any sentence of theirs it passed over."""
    out = list(nailed)
    for sentence in supported_sentences(recall, tagged):
        words = memory_words(sentence)
        if len(words & memory_words(" ".join(out))) * 2 < len(words):
            out.append(sentence)
    return out[:6]


def line_for_forgotten(recall: str, tagged: str) -> tuple[int, str] | None:
    """The line that best matches what the reader says they forgot."""
    wanted = memory_words(forgotten_part(recall))
    if not wanted:
        return None
    lines = [
        (int(p), sent, memory_words(sent))
        for p, body in re.findall(r"\[Page\s+(\d+)\]\s*([^\n]+)", tagged)
        for sent in _split_sentences(body)
        if "…" not in sent
    ]
    # A rare word such as "bag" counts for more than a name on every line.
    weight = {w: 1 / n for w in wanted if (n := sum(w in words for _, _, words in lines))}
    best = max(lines, key=lambda x: sum(weight.get(w, 0) for w in x[2]), default=None)
    return (best[0], best[1]) if best and wanted & best[2] else None


def _has_cross_script(recall_text: str, source_text: str) -> bool:
    """Return True when recall and source use different scripts (e.g. Devanagari vs Latin)."""
    non_latin = r"[\u0900-\u0dff\u0600-\u06ff\u0400-\u04ff\u3040-\u30ff\u4e00-\u9fff]"
    r_nl = bool(re.search(non_latin, recall_text or ""))
    s_nl = bool(re.search(non_latin, source_text or ""))
    return r_nl != s_nl


def evaluate_recall_offline(
    chapter: dict[str, Any],
    cleaned: str,
    tagged: str,
    page_texts: dict[int, str],
    ground_fn: Callable[[dict[str, Any], str, int], tuple[str, int, list[dict[str, float]], float]],
) -> dict[str, Any]:
    """Conservative, honest local recall comparison without false confidence or out-of-range leakage."""
    recall_tokens = extract_content_tokens(cleaned)
    source_tokens = extract_content_tokens(tagged)
    overlap = len(recall_tokens & source_tokens)

    if overlap == 0 and _has_cross_script(cleaned, tagged):
        depth = 1.0
        miscon = False
        headline = "Compare your note against the passage — local check cannot verify across languages."
        nailed: list[str] = []
    elif overlap == 0:
        depth = 0.25
        miscon = True
        headline = "That note missed this passage’s main thread."
        nailed = []
    else:
        # Offline keyword overlap cannot prove accuracy or rule out misconceptions:
        # cap depth below FSRS advancement (< 1.5 -> 1-day review) and never fabricate `nailed` praise.
        depth = round(min(1.4, 0.75 + overlap * 0.12), 2)
        miscon = False
        headline = "Compare your note against the passage — offline check cannot verify accuracy."
        nailed = []

    found = line_for_forgotten(cleaned, tagged)
    if found:
        gq, gp, grects, gfy = ground_fn(chapter, found[1], found[0])
        if gq:
            return {
                "depth_score": depth,
                "has_misconception": miscon,
                "headline": "Here is the closest line to what you forgot.",
                "nailed": nailed,
                "missed": [{"lead": "The part you forgot", "point": gq, "quote": gq, "page": gp,
                            "rects": grects, "focus_y": gfy, "asked": True}],
                "overlap": overlap,
            }

    # Select one complete verbatim sentence strictly from the bounded [start_page..end_page] excerpt
    candidates: list[tuple[int, int, str]] = []
    for p_str, body in re.findall(r"\[Page\s+(\d+)\]\s*([^\n]+)", tagged):
        pno = int(p_str)
        for sent in _split_sentences(body):
            if len(sent) < 35 or "…" in sent:
                continue
            s_toks = extract_content_tokens(sent)
            if len(s_toks) < 3:
                continue
            uncovered = len(s_toks - recall_tokens)
            # Prefer a rich sentence with details not yet in the reader's note
            priority = uncovered * 2 + len(s_toks)
            candidates.append((-priority, pno, sent))

    if not candidates:
        for pno, body in sorted(page_texts.items()):
            for sent in _split_sentences(body):
                if len(sent) >= 28:
                    s_toks = extract_content_tokens(sent)
                    candidates.append((-len(s_toks), pno, sent))

    candidates.sort(key=lambda item: (item[0], item[1]))
    missed: list[dict[str, Any]] = []
    for _, pno, sent in candidates:
        if already_recalled({"quote": sent}, cleaned, []):
            continue
        gq, gp, grects, gfy = ground_fn(chapter, sent, pno)
        if gq:
            missed.append(
                {
                    "lead": f"Passage to check (p. {gp})",
                    "point": gq,
                    "quote": gq,
                    "page": gp,
                    "rects": grects,
                    "focus_y": gfy,
                }
            )
            break

    return {
        "depth_score": depth,
        "has_misconception": miscon,
        "headline": headline,
        "nailed": nailed,
        "missed": missed,
        "overlap": overlap,
    }
