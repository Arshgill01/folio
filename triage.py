"""Modular PDF triage, structural probing, metadata cleaning, bucketing, and duplicate detection.

Designed for zero extra dependencies (stdlib + PyMuPDF) and full compatibility with
Folio's LibraryStore and SarvamClient.triage_batch.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
from pathlib import Path
from typing import Any

import pymupdf as fitz

VALID_BOOK_SHELVES = frozenset({
    "cs_ml",
    "math_eng",
    "languages",
    "fiction_narrative",
    "philosophy_mind",
})
VALID_NONBOOK_SHELVES = frozenset({"academic_paper", "nonbook_noise"})
VALID_SHELVES = VALID_BOOK_SHELVES | VALID_NONBOOK_SHELVES


# =============================================================================
# 1. Metadata Cleaning & Cover/Title-Page Extraction
# =============================================================================

_MIRROR_NOISE_RE = re.compile(
    r"(?:"
    r"\s*--\s*[0-9a-f]{12,}.*$"
    r"|\s*--\s*anna'?s\s+archive.*$"
    r"|\s*\(z-lib\.(?:io|org)\)"
    r"|\s*\(z-library\)"
    r"|\s*\[libgen[^\]]*\]"
    r"|\s*pdfcoffee\.com_"
    r"|\s*oceanofpdf\.com_"
    r"|\s*dokumen\.pub_"
    r"|\s*epdf\.pub_"
    r"|\s*vdoc\.pub_"
    r")",
    re.I,
)

_COPY_SUFFIX_RE = re.compile(
    r"(?:"
    r"\s*\(\d{1,2}\)$"
    r"|[\s_\-]+copy(?:\s*\d+)?$"
    r"|[\s_\-]+(?:compressed|ocr|clean|fixed|scanned|watermark(?:ed)?|mirror)$"
    r")",
    re.I,
)

_COPY_FILENAME_MARKER_RE = re.compile(
    r"(?:"
    r"\(\d{1,2}\)\s*\.pdf$"
    r"|(?:^|[\s_\-])copy(?:[\s_\-]|\d|\.pdf)"
    r"|(?:z-lib|z-library|pdfcoffee|oceanofpdf|dokumen\.pub|libgen|anna'?s\s*archive)"
    r"|--\s*[0-9a-f]{12,}"
    r"|(?:^|[\s_\-])(?:compressed|ocr|mirror|reprint_copy)(?:[\s_\-]|\.pdf)"
    r")",
    re.I,
)

_JUNK_META_TITLE_SUBSTRS = (
    "camscanner",
    "microsoft word",
    "microsoft powerpoint",
    "powerpoint presentation",
    "google docs",
    "google slides",
    "untitled",
    "acknowledgments",
    "http://",
    "https://",
    "www.",
    "pdfcoffee",
    "z-lib.",
    "oceanofpdf",
    "dokumen.pub",
    "layout 1",
    "indesign",
    "page1",
    "slide1",
    "ocr output",
    "printmgr",
    "print job",
)

_JUNK_META_EXT_RE = re.compile(
    r"\.(?:pdf|tex|doc|docx|ppt|pptx|key|indd|qxd|fm|odp|odt|pages|rtf|txt|html|htm|md)$",
    re.I,
)

_JUNK_META_EXACT_RE = re.compile(
    r"^(?:"
    r"(?:unit|chapter|module|section|part|lecture|week|vorlesung|slide|presentation|document|scan|img|draft|final|hw|lab|exam|quiz|notice|paper|book|notes|report|syllabus|manual|guide|thesis|cover|contents|announcements|logistics|reminders|agenda|outline)[\s_\-#.:]*[\d.\-ivx]*"
    r"|(?:table\s+of\s+contents|front\s+matter|list\s+of\s+(?:figures|tables|abbreviations))"
    r"|(?:pii|doi|arxiv)[\s:]*.*"
    r"|10\.\d{4,9}/\S+"
    r"|[\d\s._\-/]+"
    r"|[a-z]{1,3}\d{3,7}(?:[\s_\-].{0,8})?"
    r"|[0-9a-f]{8,}"
    r")$",
    re.I,
)

_JUNK_AUTHOR_EXACT = frozenset({
    "admin", "administrator", "user", "owner", "author", "unknown", "default",
    "macbook", "macbook pro", "macbook air", "imac", "apple", "dell", "hp",
    "lenovo", "asus", "acer", "microsoft", "windows", "pc", "root", "guest",
    "student", "test", "scanner", "camscanner", "adobe", "acrobat", "calibre",
    "latex", "latex user", "tex", "pdftex", "xetex", "luatex", "indesign",
    "word", "powerpoint", "keynote", "libreoffice", "openoffice", "ghostscript",
    "none", "n/a", "na", "anonymous",
})

_COVER_KICKER_RE = re.compile(
    r"^(?:"
    r"(?:first|second|third|fourth|fifth|revised|updated|classical|archival|international|student|pocket)\s+edition"
    r"|edition\s+\d+"
    r"|(?:a\s+)?(?:novel|novella|roman|monograph|textbook|handbook|workbook|series|essay|anthology|collection)$"
    r"|systems\s+monograph|writing\s*&\s*research\s+craft|craft\s*&\s*execution|classical\s+edition|archival\s+edition"
    r"|penguin\s+classics?|oxford|cambridge|springer|o'?reilly|wiley|mit\s+press|suhrkamp"
    r"|isbn[\s:\-]*[\d\-x]+"
    r"|copyright|©|all\s+rights\s+reserved|published\s+by|printed\s+in"
    r"|vol(?:ume)?\.?\s*[\divx]+$|part\s+[\divx]+$"
    r")",
    re.I,
)

_AUTHOR_PREFIX_RE = re.compile(
    r"^(?:by|written\s+by|author\s*:|von|par|por|edited\s+by|translated\s+by|लेखक\s*:?)\s+",
    re.I,
)

_NOT_AUTHOR_LINE_RE = re.compile(
    r"\b(?:"
    r"edition|press|verlag|editorial|publishing|publisher|published|copyright|rights\s+reserved"
    r"|isbn|library\s+of\s+congress|university|institute|department|monograph|series|classics?"
    r"|novella|novel|roman|textbook|workbook|handbook|guide|manual|introduction|essays?"
    r"|craft|execution|storytelling|systems|analysis|algebra|control|architecture|electromagnetism"
    r"|grammar|vocabulary|exercises?|geschichten|vokabeln|übungen|grammaire|vocabulaire|leçon|kapitel|chapter"
    r"|confidential|draft|version|rev\s+\d|slide\s+\d|page\s+\d|http|www\.|@"
    r")\b",
    re.I,
)


_PRESERVE_ACRONYMS = frozenset({
    "AI", "ML", "RL", "RLHF", "LLM", "NLP", "CS", "OS", "SQL", "API", "HTTP", "TCP", "CPU", "GPU",
    "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII",
    "A1", "A2", "B1", "B2", "C1", "C2", "N1", "N2", "N3", "N4", "N5",
})


def _smart_title_case(text: str) -> str:
    """Title-case ALL-CAPS Latin text without mangling Devanagari, CJK, acronyms, or mixed-case text."""
    has_ascii_upper = any(c.isascii() and c.isupper() for c in text)
    has_any_lower = any(c.islower() for c in text)
    if has_ascii_upper and not has_any_lower and len(text) >= 4:
        small_words = {"a", "an", "the", "and", "or", "of", "in", "on", "to", "for", "at", "by", "with", "from", "as"}
        words = text.split()
        out = []
        for i, w in enumerate(words):
            stripped = w.strip(".,:;!?()[]")
            if stripped.upper() in _PRESERVE_ACRONYMS:
                out.append(w.upper())
            elif i > 0 and w.lower() in small_words:
                out.append(w.lower())
            else:
                out.append(w.title())
        return " ".join(out)
    return text


def clean_filename_title(filename: str) -> str:
    """Clean a PDF filename into a readable candidate title."""
    stem = Path(filename).stem
    stem = _MIRROR_NOISE_RE.sub("", stem)
    # Iteratively strip copy/compression tails
    for _ in range(3):
        nxt = _COPY_SUFFIX_RE.sub("", stem).strip(" -._")
        if nxt == stem:
            break
        stem = nxt
    stem = stem.replace("_", " ").strip(" -.")
    stem = re.sub(r"\s+", " ", stem)
    return stem[:100] or filename


def is_meaningful_meta_title(meta_title: str) -> bool:
    """Return True if a PDF metadata or candidate title looks like a real human title."""
    t = (meta_title or "").strip()
    if len(t) < 3:
        return False
    # Allow 3+ char non-ASCII titles (e.g. CJK/Devanagari) but require >= 4 for pure ASCII
    if t.isascii() and len(t) < 4:
        return False
    low = t.lower()
    if any(b in low for b in _JUNK_META_TITLE_SUBSTRS):
        return False
    if _JUNK_META_EXT_RE.search(low):
        return False
    if _JUNK_META_EXACT_RE.fullmatch(low):
        return False
    # Reject strings with no alphabetic characters at all
    if not any(ch.isalpha() for ch in t):
        return False
    return True


def is_meaningful_author(author: str) -> bool:
    """Return True if a candidate author string looks like an actual person/org author."""
    a = " ".join((author or "").split()).strip(" -,:;|")
    if len(a) < 2 or len(a) > 85:
        return False
    low = a.lower()
    if low in _JUNK_AUTHOR_EXACT or low.startswith(("pdfkey", "pdfcreator", "pdf24")):
        return False
    if re.fullmatch(r"[^,]+, (?:[A-Z]{2}|Massachusetts|California|New York|London|India|USA|England|Canada)", a):
        return False
    if any(tok in low for tok in ("http://", "https://", "www.", "@", ".pdf", ".doc", ".tex", "c:\\", "/users/")):
        return False
    if not any(ch.isalpha() for ch in a):
        return False
    if sum(ch.isdigit() for ch in a) > 2:
        return False
    return True


def _clean_author_candidate(raw: str) -> str:
    s = " ".join((raw or "").split()).strip(" -,:;|•·")
    s = _AUTHOR_PREFIX_RE.sub("", s).strip()
    s = _smart_title_case(s)
    return s[:80]


def _extract_lines_with_geometry(page: fitz.Page) -> list[dict[str, Any]]:
    try:
        blocks = (page.get_text("dict") or {}).get("blocks") or []
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for b in blocks:
        for line in b.get("lines") or []:
            spans = line.get("spans") or []
            txt = " ".join((s.get("text") or "").strip() for s in spans).strip()
            txt = re.sub(r"\s+", " ", txt)
            if len(txt) < 2:
                continue
            max_sz = max((float(s.get("size") or 0.0) for s in spans), default=0.0)
            bbox = line.get("bbox") or [0.0, 0.0, 0.0, 0.0]
            out.append({
                "text": txt,
                "size": max_sz,
                "x0": float(bbox[0]),
                "y0": float(bbox[1]),
                "x1": float(bbox[2]),
                "y1": float(bbox[3]),
            })
    out.sort(key=lambda item: (round(item["y0"], 1), round(item["x0"], 1)))
    return out


_PROMO_FLYLEAF_CTA_RE = re.compile(
    r"\b(?:buy\s+a\s+copy|purchase\s+a\s+full\s+copy|get\s+your\s+own\s+copy|get\s+even\s+more\s+from|order\s+now|subscribe\s+now|download\s+the\s+full)\b",
    re.I,
)
_TOC_PAGE_HEAD_RE = re.compile(
    r"^(?:table\s+of\s+contents|contents|inhaltsverzeichnis|sommaire|[íi]ndice)$",
    re.I,
)
_INTERNAL_BOOKMARK_RE = re.compile(r"^_(?:ref|hlk|toc|bookmark)\d*$", re.I)


def extract_cover_title_from_page(page: fitz.Page) -> str:
    """Extract the most prominent title lines from a cover or title page."""
    lines = _extract_lines_with_geometry(page)
    if not lines:
        return ""
    page_joined = " ".join(ln["text"] for ln in lines)
    # Skip promotional/purchase flyleaf pages (URL + buy/purchase CTA on a sparse page)
    if len(lines) <= 18 and re.search(r"(?:https?://|www\.)", page_joined, re.I) and _PROMO_FLYLEAF_CTA_RE.search(page_joined):
        return ""
    # Skip Table of Contents pages where the leading heading is Contents / Table of Contents
    if _TOC_PAGE_HEAD_RE.match(lines[0]["text"].strip()):
        return ""
    cand = [
        ln for ln in lines
        if ln["size"] >= 14.0
        and any(ch.isalpha() for ch in ln["text"])
        and not _COVER_KICKER_RE.match(ln["text"])
        and not _AUTHOR_PREFIX_RE.match(ln["text"])
    ]
    if not cand:
        return ""
    top_sz = max(ln["size"] for ln in cand)
    title_lines = [ln for ln in cand if ln["size"] >= top_sz * 0.80]
    title_lines.sort(key=lambda ln: ln["y0"])
    seen: set[str] = set()
    uniq: list[str] = []
    for ln in title_lines:
        norm = " ".join(ln["text"].lower().split())
        if norm not in seen:
            seen.add(norm)
            uniq.append(ln["text"])
    joined = " ".join(uniq[:4])
    joined = " ".join(joined.split())[:100]
    # Collapse accidental drop-shadow consecutive repeated words/phrases
    joined = re.sub(r"\b(\w+(?:\s+\w+){0,3})\s+\1\b", r"\1", joined, flags=re.I)
    joined = _smart_title_case(joined)
    return joined if is_meaningful_meta_title(joined) else ""


def extract_cover_author_from_page(page: fitz.Page, title_text: str = "") -> str:
    """Extract an author name from a cover or title page when PDF metadata lacks one."""
    lines = _extract_lines_with_geometry(page)
    if not lines:
        return ""
    ph = float(page.rect.height or 842.0)
    title_low = (title_text or "").lower()

    # Pass 1: Explicit "By <Name>" / "Author: <Name>" / "लेखक: <Name>"
    for ln in lines:
        if _AUTHOR_PREFIX_RE.match(ln["text"]):
            cand = _clean_author_candidate(ln["text"])
            if is_meaningful_author(cand) and not _NOT_AUTHOR_LINE_RE.search(cand):
                return cand

    # Pass 2: Bottom-band or top-band (classical edition) standalone name line on cover/title page
    top_sz = max((ln["size"] for ln in lines), default=12.0)
    title_y_vals = [ln["y0"] for ln in lines if title_low and ln["text"].lower() in title_low]
    title_y0 = min(title_y_vals) if title_y_vals else ph * 0.35
    scored: list[tuple[float, str]] = []
    for ln in lines:
        txt = ln["text"].strip()
        if len(txt) < 3 or len(txt) > 55:
            continue
        if title_low and (txt.lower() in title_low or title_low in txt.lower()):
            continue
        if _COVER_KICKER_RE.match(txt) or _NOT_AUTHOR_LINE_RE.search(txt):
            continue
        if ln["size"] >= top_sz * 0.85 and top_sz >= 22.0:
            continue
        # Reject topic-list subtitles like "Queues, Tail Latency, Idempotency & Backpressure"
        if ("," in txt and ("&" in txt or len(txt.split()) >= 4)) or ":" in txt:
            continue
        words = txt.split()
        if not (1 <= len(words) <= 5):
            continue
        # Person name heuristic: capitalized words or non-Latin script name (e.g. प्रेमचंद, রবীন্দ্রনাথ ঠাকুর)
        is_non_ascii_name = (not txt.isascii()) and len(words) <= 4 and not any(ch.isdigit() for ch in txt)
        latin_cap_ratio = sum(1 for w in words if w[0].isupper() or w.lower() in ("de", "van", "von", "al", "bin", "dr.", "prof.")) / len(words)
        if not is_non_ascii_name and latin_cap_ratio < 0.75:
            continue
        if not is_meaningful_author(txt):
            continue
        score = 0.0
        if ln["y0"] >= ph * 0.75:
            score += 3.0
        elif ln["y0"] >= ph * 0.62:
            score += 1.6
        elif ln["y0"] <= ph * 0.25 and ln["y0"] < title_y0 - 40 and ln["size"] >= 12.0:
            # Classical top-of-cover author placement (e.g., Penguin Classics)
            score += 2.6
        if 10.5 <= ln["size"] <= 19.0:
            score += 1.5
        if re.match(r"^(?:dr\.?|prof\.?|आचार्य|श्री)\s+", txt, re.I):
            score += 2.0
        if 2 <= len(words) <= 3:
            score += 1.4
        elif len(words) == 4:
            score += 0.6
        elif len(words) == 1 and is_non_ascii_name:
            score += 1.0
        else:
            score -= 0.8
        scored.append((score, _clean_author_candidate(txt)))

    if scored:
        scored.sort(key=lambda kv: kv[0], reverse=True)
        if scored[0][0] >= 2.4:
            return scored[0][1]
    return ""


def _extract_copyright_author(front_text: str) -> str:
    m = re.search(
        r"(?:copyright|©)\s*(?:©\s*)?(?:19|20)\d{2}\s+(?:by\s+)?([A-Z][A-Za-z.\-']+(?:\s+[A-Z][A-Za-z.\-']+){1,3})",
        front_text,
    )
    if m:
        cand = _clean_author_candidate(m.group(1))
        if is_meaningful_author(cand) and not _NOT_AUTHOR_LINE_RE.search(cand):
            return cand
    return ""


def extract_title_and_author(
    doc: fitz.Document,
    path: Path,
    meta: dict[str, Any],
    front_digest: str,
) -> tuple[str, str]:
    """Recover clean (title, author) combining PDF metadata, pages 1..5 cover/title pages, and filename."""
    meta_title = " ".join((meta.get("title") or "").split()).strip()
    meta_author = " ".join((meta.get("author") or "").split()).strip()
    fn_title = clean_filename_title(path.name)

    cover_title = ""
    cover_author = ""
    # Inspect up to the first 5 pages to find the first text-bearing cover/title page
    # (handles image-only cover on p.1, blank p.2, title page on p.3!)
    pages_checked = 0
    for idx in range(min(5, len(doc))):
        pg = doc[idx]
        ptxt = " ".join(pg.get_text("text").split())
        if len(ptxt) < 4:
            continue
        pages_checked += 1
        # Stop scanning for title page once we hit dense body prose (> 900 chars) after checking at least 1 page
        if pages_checked > 1 and len(ptxt) > 900:
            break
        ct = extract_cover_title_from_page(pg)
        if ct and not cover_title:
            cover_title = ct
        ca = extract_cover_author_from_page(pg, title_text=cover_title or meta_title)
        if ca and not cover_author:
            cover_author = ca
        if cover_title and cover_author:
            break

    # Choose best title
    meta_ok = is_meaningful_meta_title(meta_title)
    if meta_ok and (
        " " in meta_title
        or not meta_title.isascii()
        or len(fn_title.split()) < 2
        or not is_meaningful_meta_title(fn_title)
    ):
        title = _smart_title_case(meta_title)[:100]
    elif cover_title:
        title = cover_title[:100]
    elif meta_ok:
        title = _smart_title_case(meta_title)[:100]
    else:
        title = fn_title[:100]

    # Choose best author
    if is_meaningful_author(meta_author):
        author = _clean_author_candidate(meta_author)
    elif cover_author:
        author = cover_author
    else:
        author = _extract_copyright_author(front_digest)

    return title, author[:80]


# =============================================================================
# 2. Structural & Text Probing (Multi-Region Sampling + Fingerprinting)
# =============================================================================

def compute_exact_fingerprint(path: Path) -> str:
    """Only identical file content qualifies as an exact duplicate."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _normalize_for_shingles(text: str) -> list[str]:
    low = text.lower()
    # Keep Unicode word tokens (letters/digits across Latin, Devanagari, CJK, etc.)
    tokens = re.findall(r"[^\W\d_]{2,}", low, flags=re.UNICODE)
    return tokens


def _extract_shingle_hashes(page_texts: list[str], k: int = 3, max_hashes: int = 280) -> list[int]:
    """Deterministic bottom-k MinHash sketch of k-word shingles (k=3 tolerates OCR typos)."""
    hashes: set[int] = set()
    for txt in page_texts:
        toks = _normalize_for_shingles(txt)
        if len(toks) < k:
            continue
        for i in range(0, len(toks) - k + 1):
            sh = " ".join(toks[i : i + k]).encode("utf-8")
            hv = int.from_bytes(hashlib.blake2b(sh, digest_size=8).digest(), "big")
            hashes.add(hv)
    if not hashes:
        return []
    # Keep smallest N hashes (MinHash bottom-k sketch — preserves Jaccard estimation!)
    return sorted(hashes)[:max_hashes]


def _detect_two_column_page(page: fitz.Page) -> bool:
    """Return True if a page exhibits a clean two-column text block layout."""
    pw = float(page.rect.width or 595.0)
    mid = pw * 0.5
    try:
        blocks = page.get_text("blocks") or []
    except Exception:
        return False
    left_chars = 0
    right_chars = 0
    spanning_chars = 0
    left_blocks = 0
    right_blocks = 0
    for b in blocks:
        x0, y0, x1, y1, txt = float(b[0]), float(b[1]), float(b[2]), float(b[3]), str(b[4] or "").strip()
        if len(txt) < 25:
            continue
        # Ignore top headers / bottom footers
        ph = float(page.rect.height or 842.0)
        if y1 < ph * 0.09 or y0 > ph * 0.92:
            continue
        width = x1 - x0
        if x1 <= mid + pw * 0.03 and width <= pw * 0.52:
            left_chars += len(txt)
            left_blocks += 1
        elif x0 >= mid - pw * 0.03 and width <= pw * 0.52:
            right_chars += len(txt)
            right_blocks += 1
        else:
            spanning_chars += len(txt)
    total = left_chars + right_chars + spanning_chars
    if total < 200 or left_blocks == 0 or right_blocks == 0:
        return False
    col_ratio = (left_chars + right_chars) / total
    balance = min(left_chars, right_chars) / max(1, max(left_chars, right_chars))
    return col_ratio >= 0.65 and balance >= 0.30


def _page_typography_stats(page: fitz.Page) -> dict[str, float]:
    """Compute font size, line length, bullet ratio, and image coverage for one page."""
    try:
        d = page.get_text("dict") or {}
    except Exception:
        return {"median_font": 0.0, "avg_line_len": 0.0, "bullet_ratio": 0.0, "short_line_ratio": 0.0, "image_area_ratio": 0.0}
    font_samples: list[float] = []
    line_lens: list[int] = []
    bullet_lines = 0
    short_lines = 0
    bullet_re = re.compile(r"^(?:[•◦▪‣▸►\-–—*]|\(\w\)|[a-z]\)|\d+[.)])\s+")
    for b in d.get("blocks") or []:
        if b.get("type") == 0:
            for line in b.get("lines") or []:
                spans = line.get("spans") or []
                txt = " ".join((s.get("text") or "").strip() for s in spans).strip()
                if not txt:
                    continue
                line_lens.append(len(txt))
                if len(txt) < 42:
                    short_lines += 1
                if bullet_re.match(txt):
                    bullet_lines += 1
                for sp in spans:
                    stxt = (sp.get("text") or "").strip()
                    sz = float(sp.get("size") or 0.0)
                    if stxt and sz > 1.0:
                        # Weight font size roughly by span length (capped)
                        reps = max(1, min(20, len(stxt) // 6))
                        font_samples.extend([sz] * reps)

    page_area = max(1.0, float(page.rect.width * page.rect.height))
    img_area = 0.0
    try:
        for info in page.get_image_info(xrefs=False) or []:
            bbox = info.get("bbox")
            if bbox:
                w = max(0.0, float(bbox[2]) - float(bbox[0]))
                h = max(0.0, float(bbox[3]) - float(bbox[1]))
                img_area += w * h
    except Exception:
        pass

    n_lines = len(line_lens)
    return {
        "median_font": statistics.median(font_samples) if font_samples else 0.0,
        "avg_line_len": (sum(line_lens) / n_lines) if n_lines else 0.0,
        "bullet_ratio": (bullet_lines / n_lines) if n_lines else 0.0,
        "short_line_ratio": (short_lines / n_lines) if n_lines else 0.0,
        "image_area_ratio": min(1.0, img_area / page_area),
    }


def extract_pdf_signals(doc: fitz.Document, path: Path) -> dict[str, Any]:
    """Extract stratified text excerpts, layout metrics, metadata, and dedup fingerprints."""
    pages = len(doc)
    meta = doc.metadata or {}
    toc = doc.get_toc() or []
    toc_clean = [
        (lvl, t, pg)
        for lvl, t, pg in toc
        if (t or "").strip() and not _INTERNAL_BOOKMARK_RE.match(str(t).strip())
    ]

    front_indices = list(range(0, min(8, pages)))
    body_indices: list[int] = []
    if pages >= 6:
        for frac in (0.25, 0.45, 0.65, 0.80):
            idx = min(pages - 1, max(1, int(pages * frac)))
            if idx not in body_indices:
                body_indices.append(idx)
    else:
        body_indices = list(range(1, pages))

    end_indices: list[int] = []
    for idx in (pages - 2, pages - 1):
        if 0 <= idx < pages and idx not in end_indices:
            end_indices.append(idx)

    sampled_indices = sorted(set(front_indices + body_indices + end_indices))
    page_texts: dict[int, str] = {}
    page_raw_texts: dict[int, str] = {}
    aspects: list[float] = []
    for idx in sampled_indices:
        pg = doc[idx]
        rect = pg.rect
        if rect.height > 0:
            aspects.append(float(rect.width) / float(rect.height))
        raw = pg.get_text("text") or ""
        page_raw_texts[idx] = raw
        page_texts[idx] = " ".join(raw.split())

    front_chunks: list[str] = []
    front_chars = 0
    for idx in front_indices:
        txt = page_texts[idx]
        front_chars += len(txt)
        if txt:
            front_chunks.append(f"[p.{idx + 1}] {txt[:420]}")
    front_avg_chars = front_chars // max(1, len(front_indices))

    body_char_counts = [len(page_texts[idx]) for idx in body_indices] if body_indices else [len(page_texts[idx]) for idx in front_indices]
    body_avg_chars = int(sum(body_char_counts) / max(1, len(body_char_counts)))
    body_median_chars = int(statistics.median(body_char_counts)) if body_char_counts else 0
    all_char_counts = [len(page_texts[idx]) for idx in sampled_indices]
    overall_avg_chars = int(sum(all_char_counts) / max(1, len(all_char_counts)))
    text_pages = sum(1 for c in body_char_counts if c >= 45)
    text_page_ratio = text_pages / max(1, len(body_char_counts))

    # Smart needs_ocr: only True when BOTH body AND front lack embedded text
    # (prevents false needs_ocr on books with 8-12 illustrated plates before chapter 1!)
    needs_ocr = (body_median_chars < 60 and body_avg_chars < 65 and front_avg_chars < 65)

    # Typography & layout on up to 4 body pages
    typo_indices = body_indices[:4] if body_indices else front_indices[:3]
    typo_stats = [_page_typography_stats(doc[idx]) for idx in typo_indices]
    fonts = [t["median_font"] for t in typo_stats if t["median_font"] > 0]
    median_font_size = round(statistics.median(fonts), 1) if fonts else 0.0
    avg_line_len = round(sum(t["avg_line_len"] for t in typo_stats) / max(1, len(typo_stats)), 1)
    bullet_ratio = round(sum(t["bullet_ratio"] for t in typo_stats) / max(1, len(typo_stats)), 3)
    short_line_ratio = round(sum(t["short_line_ratio"] for t in typo_stats) / max(1, len(typo_stats)), 3)
    image_area_ratio = round(sum(t["image_area_ratio"] for t in typo_stats) / max(1, len(typo_stats)), 3)

    two_col_hits = sum(1 for idx in typo_indices if _detect_two_column_page(doc[idx]))
    two_column_ratio = round(two_col_hits / max(1, len(typo_indices)), 3)

    median_aspect = round(statistics.median(aspects), 3) if aspects else 0.707
    orientation = "landscape" if median_aspect >= 1.15 else "portrait"

    body_text_joined = "\n".join(page_raw_texts[idx] for idx in body_indices)
    end_text_joined = "\n".join(page_raw_texts[idx] for idx in end_indices)
    front_raw_joined = "\n".join(page_raw_texts[idx] for idx in front_indices[:4])

    # Capture compact early front-matter (pages 5..16) for non-OCR documents so TOCs,
    # acknowledgments, errata, and Executive Summary sections after blank/cover pages are visible.
    early_chunks: list[str] = []
    if not needs_ocr and pages >= 8:
        for idx in range(4, min(16, pages)):
            raw_p = page_raw_texts[idx] if idx in page_raw_texts else (doc[idx].get_text("text") or "")
            if raw_p.strip():
                early_chunks.append(raw_p[:700])
    early_matter = "\n".join(early_chunks)[:3800]

    non_ws = [c for c in body_text_joined if not c.isspace()]
    digit_ratio = round(sum(1 for c in non_ws if c.isdigit()) / max(1, len(non_ws)), 3)

    front_digest = "\n".join(front_chunks)[:1800]
    body_digest = "\n".join(f"[p.{idx + 1}] {page_texts[idx][:480]}" for idx in body_indices if page_texts[idx])[:1800]
    end_digest = "\n".join(f"[p.{idx + 1}] {page_texts[idx][:480]}" for idx in end_indices if page_texts[idx])[:950]

    title, author = extract_title_and_author(doc, path, meta, front_raw_joined)

    # Shingles from interior/body pages (skips p.1 cover/mirror watermark) for near-duplicate detection
    shingle_pages = [page_texts[idx] for idx in sorted(set(body_indices + [i for i in front_indices if i >= 2])) if len(page_texts[idx]) >= 80]
    text_shingles = _extract_shingle_hashes(shingle_pages) if (not needs_ocr and sum(len(s) for s in shingle_pages) >= 400) else []

    return {
        "title": title,
        "author": author,
        "pages": pages,
        "avg_chars": max(front_avg_chars, body_avg_chars) if not needs_ocr else overall_avg_chars,
        "front_avg_chars": front_avg_chars,
        "body_avg_chars": body_avg_chars,
        "body_median_chars": body_median_chars,
        "text_page_ratio": round(text_page_ratio, 3),
        "needs_ocr": needs_ocr,
        "meta_title": (meta.get("title") or "").strip(),
        "meta_author": (meta.get("author") or "").strip(),
        "creator": (meta.get("creator") or "").strip()[:80],
        "producer": (meta.get("producer") or "").strip()[:80],
        "subject": (meta.get("subject") or "").strip()[:120],
        "toc_raw": toc,
        "toc_preview": [f"L{lvl} p.{pg}: {t}" for lvl, t, pg in toc_clean[:16]],
        "front_digest": front_digest,
        "front_raw": front_raw_joined[:2600],
        "early_matter": early_matter,
        "body_digest": body_digest,
        "body_raw": body_text_joined[:3200],
        "end_digest": end_digest,
        "end_raw": end_text_joined[:2000],
        "aspect_ratio": median_aspect,
        "orientation": orientation,
        "median_font_size": median_font_size,
        "avg_line_len": avg_line_len,
        "bullet_ratio": bullet_ratio,
        "short_line_ratio": short_line_ratio,
        "image_area_ratio": image_area_ratio,
        "two_column_ratio": two_column_ratio,
        "digit_ratio": digit_ratio,
        "exact_fingerprint": compute_exact_fingerprint(path),
        "text_shingles": text_shingles,
    }


# =============================================================================
# 3. Principled Multi-Signal Book vs Non-Book, Shelf & Cognitive Load Classifier
# =============================================================================

_ISBN_RE = re.compile(r"\bisbn(?:-1[03])?\s*[:#]?\s*(?:97[89][\-\s]?)?[\d\-\s]{9,17}[\dxX]\b", re.I)
_PUBLISHER_RE = re.compile(
    r"\b(?:"
    r"all\s+rights\s+reserved|library\s+of\s+congress|cataloging-in-publication"
    r"|first\s+(?:edition|printing|paperback)|second\s+edition|third\s+edition|fourth\s+edition"
    r"|published\s+by|printed\s+in\s+(?:the\s+)?[a-z]+|a\s+work\s+of\s+fiction"
    r"|university\s+press|technical\s+press|verlag|erste\s+auflage|alle\s+rechte\s+vorbehalten|impressum"
    r"|editorial\s+[a-z]+|primera\s+edición|todos\s+los\s+derechos\s+reservados|éditions"
    r")\b|(?:प्रकाशक|प्रथम\s+संस्करण|सर्वाधिकार\s+सुरक्षित)",
    re.I,
)
_CHAPTER_HEAD_RE = re.compile(
    r"(?:^|\n|\[p\.\d+\]\s*)(?:"
    r"chapter\s+(?:\d+|[ivx]+)\b|book\s+[ivx]+\b|part\s+(?:\d+|[ivx]+)\b"
    r"|kapitel\s+\d+\b|chapitre\s+\d+\b|cap[ií]tulo\s+\d+\b"
    r"|le[çc]on\s+\d+\b|lektion\s+\d+\b|lesson\s+\d+\b"
    r"|अध्याय\s*\d+|第\s*\d+\s*課"
    r")",
    re.I,
)
_TOC_WORD_RE = re.compile(
    r"\b(?:table\s+of\s+contents|contents|inhaltsverzeichnis|sommaire|[íi]ndice)\b|(?:विषय[\-\s]?सूची|अनुक्रमणिका|目次)",
    re.I,
)

# Standalone Abstract / Zusammenfassung / Résumé header on first pages (NOT prose mentioning "the abstract")
_STANDALONE_ABSTRACT_RE = re.compile(
    r"(?:^|\n)\s*(?:abstract|zusammenfassung|r[ée]sum[ée]|resumen)\s*(?:[:.\-—]\s*|\n)",
    re.I,
)
_REFERENCES_HEAD_RE = re.compile(
    r"(?:^|\n)\s*(?:references|literaturverzeichnis|r[ée]f[ée]rences|referencias)\s*(?:\n|$)",
    re.I,
)
_PAPER_ID_RE = re.compile(
    r"(?:\barxiv\s*:\s*\d{4}\.\d{4,5}|\barxiv\s+preprint|\bdoi\s*:\s*10\.\d{4,9}/\S+|\b10\.\d{4,9}/[a-z0-9.\-_/]+"
    r"|\bpii\s*:\s*[a-z0-9\-()]+|\bjel\s+classification\b|\bindex\s+terms\b"
    r"|\b(?:keywords|schl[üu]sselw[öo]rter|mots[\-\s]cl[ée]s)\s*:)",
    re.I,
)
_PAPER_VENUE_RE = re.compile(
    r"\b(?:"
    r"proceedings\s+of|symposium\s+on|conference\s+on|transactions\s+on|journal\s+of"
    r"|international\s+conference|workshop\s+on|neurips|icml|iclr|cvpr|acl|emnlp|sosp|osdi|sigcomm|ieee|acm"
    r"|vol\.\s*\d+,?\s*no\.\s*\d+|pp\.\s*\d+[\-–]\d+|living\s+rev\.|gi-jahrestagung"
    r")\b",
    re.I,
)
_ACADEMIC_EMAIL_RE = re.compile(r"[\w.{},]+@[\w.\-]+\.(?:edu|ac\.[a-z]{2}|mpg\.de|tum\.de|eth[z]?\.ch|cnrs\.fr|inria\.fr)\b", re.I)
_CITATION_BRACKET_RE = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_ET_AL_RE = re.compile(r"\bet\s+al\.?(?:,|\s*\(\d{4}\)|\s*\d{4})?", re.I)
_PAPER_SECTION_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\.?\s+)?(?:introduction|related\s+work|methodology|experimental\s+setup|evaluation|limitations\s+and\s+future\s+work|einleitung)\b",
    re.I,
)

_SLIDE_CREATOR_RE = re.compile(r"powerpoint|keynote|impress|google\s+slides|canva|prezi|beamer", re.I)
_SLIDE_TEXT_RE = re.compile(
    r"(?:^|\n|\s)(?:slide\s+\d+|folie\s+\d+|vorlesung\s+\d+|workshop\s+slides|q\s*&\s*a\b|thank\s+you!?$|\d+\s*/\s*\d+\s*$)",
    re.I | re.M,
)

# Non-book administrative / exam / financial / legal / CV / datasheet patterns (multilingual)
_NOISE_CLUSTERS: dict[str, list[re.Pattern[str]]] = {
    "syllabus": [
        re.compile(r"\b(?:course\s+syllabus|syllabus|credit\s+structure|grading\s+policy|office\s+hours|prerequisites|late\s+policy|academic\s+integrity|honor\s+code|weekly\s+schedule|course\s+code|even_sem|odd_sem)\b", re.I),
        re.compile(r"\b(?:modulhandbuch|pr[üu]fungsordnung|leistungspunkte|ects|arbeitsaufwand|pr[üu]fungsleistung|regelstudienzeit|studienverlaufsplan|modulnummer)\b", re.I),
        re.compile(r"\b(?:programme\s+du\s+cours|modalit[ée]s\s+d'[ée]valuation|cr[ée]dits\s+ects|emploi\s+du\s+temps|contr[ôo]le\s+continu|calendrier\s+des\s+s[ée]ances|plan\s+de\s+estudios)\b", re.I),
        re.compile(r"(?:पाठ्यक्रम|समय[\-\s]?सारणी)"),
    ],
    "exam_homework": [
        re.compile(r"\b(?:seating\s+plan|invigilator|end-semester|mid-semester|midsem|question\s+paper|max(?:imum)?\s+marks|time\s+allowed|attempt\s+all|calculators\s+are\s+permitted|admit\s+card|hall\s+ticket)\b", re.I),
        re.compile(r"\b(?:homework\s+assignment|assignment\s+\d+|due\s+date|gradescope|submission\s+instructions|grading\s+rubric|late\s+submissions|%\s+of\s+final\s+grade)\b", re.I),
        re.compile(r"\b(?:examen\s+final|convocatoria|puntuaci[óo]n\s+m[áa]xima|pregunta\s+\d+|klausur|zeitvorgabe)\b", re.I),
        re.compile(r"(?:परीक्षा|प्रश्न\s*पत्र|पूर्णांक|सभी\s+प्रश्न\s+अनिवार्य|प्रवेश\s+पत्र|अंक\s*])"),
    ],
    "financial": [
        re.compile(r"\b(?:account\s+statement|bank\s+statement|tax\s+invoice|invoice\s+no|gstin|ifsc|opening\s+balance|closing\s+balance|total\s+debits|total\s+credits|amount\s+due|transaction\s+ledger|statement\s+period|payslip|salary\s+slip|form\s+16|form\s+1040)\b", re.I),
        re.compile(r"\b(?:form\s+10-k|annual\s+report|consolidated\s+statements?\s+of|adjusted\s+ebitda|earnings\s+per\s+share|forward-looking\s+statements|risk\s+factors|securities\s+act|total\s+liabilities|cash\s+and\s+cash\s+equivalents|fiscal\s+year\s+ended)\b", re.I),
        re.compile(r"\b(?:rechnung|rechnungsnummer|facture|montant\s+total|factura|importe\s+total)\b", re.I),
        re.compile(r"(?:निविदा\s+सूचना|कार्यालय\s+आदेश|अधिसूचना|कुल\s+(?:अनुमानित\s+)?राशि|अंतिम\s+तिथि|प्रशासनिक\s+अधिकारी)"),
    ],
    "resume_cv": [
        re.compile(r"\b(?:curriculum\s+vitae|lebenslauf|work\s+experience|selected\s+publications|references\s*:\s*available\s+upon\s+request|github\.com/|linkedin\.com/|gpa\s*:\s*\d)\b", re.I),
    ],
    "legal": [
        re.compile(r"\b(?:master\s+services\s+agreement|non-disclosure|in\s+witness\s+whereof|now,\s+therefore|whereas,|indemnification|limitation\s+of\s+liability|governing\s+law|confidential\s+information|parties\s+agree\s+as\s+follows|hereinafter|hereunder|lease\s+agreement|terms\s+of\s+service|privacy\s+policy)\b", re.I),
    ],
    "datasheet": [
        re.compile(
            r"\b(?:data\s*sheet|absolute\s+maximum\s+ratings|electrical\s+(?:characteristics|specifications?)|mechanical\s+specifications?"
            r"|recommended\s+operating\s+conditions|pinout|pin\s+(?:layout|assignment|description|configuration|mapping|overview)"
            r"|ordering\s+information|functional\s+block\s+diagram|package\s+information|surface-mount\s+footprint"
            r"|fcc\s+compliance|rohs\s+notice|warranty\s+disclaimer|legal\s+disclaimer\s+notice"
            r"|not\s+recommended\s+for\s+new\s+designs|revision\s+history|product\s+overview"
            r"|operating\s+voltage|ambient\s+temperature|supply\s+current|esd\s+ratings"
            r"|merchantability\s+and\s+fitness\s+for\s+a\s+particular\s+purpose)\b",
            re.I,
        ),
    ],
    "standards_spec": [
        re.compile(
            r"\b(?:internet\s+engineering\s+task\s+force|request\s+for\s+comments|status\s+of\s+this\s+memo|standards\s+track"
            r"|normative\s+references|informative\s+references|w3c\s+recommendation|iso/iec\s+\d+"
            r"|special\s+publication\s+\d|technical\s+series\s+publication|technical\s+(?:specification|standard|requirements\s+for)"
            r"|federal\s+information\s+processing\s+standard|this\s+section\s+is\s+(?:informative|normative)"
            r"|withdrawn\s+publication|superseding\s+publication|superseded\s+by|statutory\s+responsibilities"
            r"|conformance\s+requirements|definitions\s+and\s+abbreviations|terms\s+and\s+definitions|errata)\b",
            re.I,
        ),
    ],
    "policy_report": [
        re.compile(
            r"\b(?:publishing\s+agency|working\s+group(?:\s+members)?|task\s+force|steering\s+committee|advisory\s+committee"
            r"|suggested\s+citation|(?:in\s+writing|contributions\s+to|production\s+of|associated\s+with|purpose\s+of)\s+this\s+report"
            r"|national\s+strategy|policy\s+brief|discussion\s+paper|strategy\s+paper|white\s+paper|technical\s+report"
            r"|way\s+forward|actions\s+for\s+(?:the\s+)?government|policy\s+recommendations|key\s+recommendations|action\s+plan"
            r"|background\s+and\s+context)\b",
            re.I,
        ),
    ],
    "travel_ticket": [
        re.compile(r"\b(?:electronic\s+ticket|booking\s+reference|pnr\b|boarding\s+pass|boarding\s+gate|travel\s+itinerary|flight\s+[a-z]{2}[\-\s]?\d+|check-in\s+baggage|hotel\s+confirmation|total\s+fare\s+paid|passenger\s*:|seat\s*:\s*\d+[a-f])\b", re.I),
    ],
    "medical_report": [
        re.compile(r"\b(?:laboratory\s+report|pathology|diagnostic\s+laboratory|patient\s+name|sample\s+id|biological\s+reference\s+interval|reference\s+range|observed\s+value|mg/dl|g/dl|hemoglobin|pathologist|referred\s+by\s*:\s*dr\.?)\b", re.I),
    ],
    "user_manual": [
        re.compile(r"\b(?:user\s+manual|instruction\s+booklet|owner'?s\s+manual|important\s+safeguards|troubleshooting\s+guide|limited\s+(?:product\s+)?warranty|technical\s+specifications|do\s+not\s+immerse|descale|safety\s+instructions|model\s*:?\s*[a-z]{2,}\d{2,})\b", re.I),
    ],
}

_SCAN_NONBOOK_FN_RE = re.compile(
    r"\b(?:invoice|receipt|seating|syllabus|timetable|statement|tax|bill|payslip|salary|ticket|boarding|admit|contract|agreement|resume|cv|exam|question[\s_]?paper|notice|tender|form[\s_]?\d+|deck|slides?|presentation)\b",
    re.I,
)

# Structural genre detectors (case-sensitive normative modals, report executive summary heading, corporate letter salutation)
_NORMATIVE_MODAL_RE = re.compile(
    r"(?<=[a-z,;)\]])\s+(?:SHALL\s+NOT|SHALL|MUST\s+NOT|MUST|SHOULD\s+NOT|SHOULD|MAY)(?=\s+[a-z])"
)
_EXEC_SUMMARY_HEAD_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\.?\s+)?executive\s+summary\b",
    re.I,
)
_SHAREHOLDER_SALUTATION_RE = re.compile(
    r"(?:^|\n)\s*(?:to\s+(?:the|our)\s+(?:shareholders|stockholders|shareowners|investors|limited\s+partners)(?:\s+of\b)?"
    r"|dear\s+(?:fellow\s+)?(?:shareholders|stockholders|shareowners|investors|limited\s+partners)\b"
    r"|letter\s+to\s+(?:the\s+)?(?:shareholders|stockholders)\b)",
    re.I,
)
_INVESTOR_LETTER_CUE_RE = re.compile(
    r"\b(?:shareholders?|stockholders?|shareowners?|dividends?|earnings|per-share|capital\s+gains?"
    r"|market\s+value|book\s+value|annual\s+meeting|annual\s+percentage\s+change|fiscal\s+year"
    r"|share\s+repurchases?|buybacks?|balance\s+sheet|s&p\s*500)\b",
    re.I,
)
_NARRATIVE_DIALOGUE_RE = re.compile(
    r"\b(?:said|replied|answered|asked|cried|whispered|murmured|exclaimed|objected|laughed|smiled|sighed|muttered|shouted)\b",
    re.I,
)


def _match_pattern_set(patterns: list[re.Pattern[str]], text: str) -> set[str]:
    hits: set[str] = set()
    for pat in patterns:
        for m in pat.finditer(text):
            hits.add(m.group(0).strip().lower())
    return hits


def _count_pattern_hits(patterns: list[re.Pattern[str]], text: str) -> int:
    return len(_match_pattern_set(patterns, text))


def _score_shelves(
    title: str,
    filename: str,
    toc_text: str,
    sample_text: str,
) -> dict[str, float]:
    """Score the 5 book shelves using weighted multilingual lexical signals."""
    # Give title + TOC higher weight than raw body prose
    header_hay = f"{title} {re.sub(r'[_\-]+', ' ', filename)} {toc_text}".lower()
    body_hay = sample_text.lower()

    def _wsum(weighted_terms: list[tuple[str, float]]) -> float:
        total = 0.0
        for pat, w in weighted_terms:
            if re.search(pat, header_hay, re.I):
                total += w * 1.8
            elif re.search(pat, body_hay, re.I):
                total += w
        return total

    scores: dict[str, float] = {}

    # 1. Languages (strictly pedagogical / language-learning, NOT merely non-English!)
    scores["languages"] = _wsum([
        (r"\b(?:phonology|pronunciation|language course|language institute|foreign service institute|language drills|phonetics)\b", 2.7),
        (r"\b(?:cefr|a1|a2|b1|b2|c1|jlpt|n5|n4|n3|hsk)\b", 2.8),
        (r"\b(?:grammar|grammatik|grammaire|gram[áa]tica|workbook|vokabeln|wortschatz|vocabulaire|vocabulary|flashcards?|conjugat\w*|konjugation|postpositions?|hiragana|katakana|devanagari\s+script)\b", 2.4),
        (r"(?:शब्दावली|व्याकरण|文法|語彙|練習問題|第\d+課)", 2.6),
        (r"\b(?:graded\s+reader|graded\s+exercises|learn\s+(?:hindi|german|french|spanish|japanese)|deutsch\s+lernen|studienkolleg|menschen|lektion\s+\d+|le[çc]on\s+\d+|dialogue|exercices\s+corrig[ée]s|übungen)\b", 2.4),
        (r"\b(?:short\s+stories|kurze\s+geschichten)\b", 1.1),
    ])

    # 2. Math & Engineering
    scores["math_eng"] = _wsum([
        (r"\b(?:mathematics|mathematical|discrete\s+math\w*|combinatorics|number\s+theory|recurrence\s+relation\w*|theorem|lemma|corollary|q\.e\.d\.?|hilbert\s+space|banach\s+space|eigenvalue\w*|eigenvector\w*|spectral|operator\s+theory|functional\s+analysis|linear\s+algebra|vector\s+space|cauchy-schwarz|integral\s+operator|resolvent|matrix|matrices|polynomial)\b", 2.4),
        (r"\b(?:satz\s+\d|beweis\b|vektorr[äa]ume\w*|eigenwerte\w*|matrizen|charakteristische\w*\s+polynom|diagonalisierbar|lineare\s+algebra|analytische\s+geometrie|mathematik|physik)\b", 2.6),
        (r"\b(?:laplace\s+transform|bode\s+plot|nyquist|lyapunov|kalman\s+filter|riccati|state-space|control\s+systems?|control\s+engineering|feedback\s+systems?|transfer\s+function|damping\s+ratio|differential\s+equation\w*)\b", 2.5),
        (r"\b(?:electromagnetism|maxwell\s+equation\w*|gauss'?s\s+law|dielectric|electrostatics|magnetostatics|permittivity|polarization|quantum|thermodynamics|mechanics|fluid\s+dynamics|signal\s+processing|fourier|calculus|topology|probability\s+theory|statistics)\b", 2.4),
        (r"\b(?:engineering|textbook\s+with\s+exercises|worked\s+examples)\b", 0.9),
    ])

    # 3. CS & ML
    scores["cs_ml"] = _wsum([
        (r"\b(?:reinforcement\s+learning|rlhf|ppo|dpo|grpo|reward\s+model|kl[\-\s]?(?:penalty|divergence)|deep\s+learning|machine\s+learning|neural\s+network\w*|transformer\w*|self-attention|variational\s+inference|elbo|diffusion\s+model\w*|backpropagation|kv-cache|llm|language\s+model\w*)\b", 2.6),
        (r"\b(?:distributed\s+systems?|consensus\s+systems?|raft|paxos|storage\s+engine\w*|lsm-tree|memtable|bloom\s+filter|compaction|replication|linearizability|backpressure|microservice\w*|p99|tail\s+latency|thread\s+pool|queue|queues)\b", 2.4),
        (r"\b(?:concurrency|rust|tokio|mutex|rwlock|atomic\w*|async\s+runtime\w*|python|c\+\+|compiler\w*|operating\s+system\w*|database\w*|sql|algorithm\w*|data\s+structure\w*|software\s+engineering|programming|kubernetes|docker)\b", 2.0),
    ])

    # 4. Philosophy, Mind & Craft
    scores["philosophy_mind"] = _wsum([
        (r"\b(?:liberty|freedom of thought|civil disobedience|political thought|non-?violence|self[- ]government|moral philosophy|home rule|political theory)\b", 2.6),
        (r"\b(?:meditations|stoic\w*|seneca|marcus\s+aurelius|epictetus|philosophy|ethics|judgment|restraint|attention|focus|concentration|mindfulness|procrastin\w*|shipping|craft|creativity|decision-making|psychology|cognitive|reflection|steadiness|solitary\s+thinking|yoga|virtue|dharma|epistemology|metaphysics|consciousness|contemplation|spirituality|detachment|selfless)\b", 2.2),
        (r"\b(?:scientific\s+papers|writing\s+craft|revision|persuasive\s+talks|storytelling|architecture|vernacular|courtyard\w*|built\s+form|clarity|pacing|visual\s+restraint)\b", 2.2),
        (r"(?:दर्शन|एकाग्रता|आत्मचिंतन|विवेक|ध्यान|संयम|मन\s+का\s+स्वभाव)", 2.8),
        (r"\b(?:philosophie|ethik|aufmerksamkeit|achtsamkeit)\b", 2.2),
    ])

    # 5. Fiction & Narrative Non-Fiction
    scores["fiction_narrative"] = _wsum([
        (r"\b(?:novels|classic literature|literary fiction|short story|fairy tales|romance novel)\b", 2.5),
        (r"\b(?:novel|novella|short\s+stories|a\s+work\s+of\s+fiction|memoir|biography|autobiography|travelogue|slow\s+journeys|chronicle|anthology|poetry|poems)\b", 2.4),
        (r"\b(?:roman|erz[äa]hlung\w*|cuentos|relatos|novela)\b", 2.4),
        (r"(?:उपन्यास|कहानी|कथा|गाँव|किसान|आँगन)", 2.5),
        (r"\b(?:ferry|harbor|courtyard|grandfather|lighthouse|orchard|village|lanterns|river|shepherds|mountain\s+pass|footbridge|novembernebel|garten|schreibtisch|sierra|plaza|campanas)\b", 1.3),
    ])

    # Narrative prose dialogue-attribution density (novels, memoirs, short stories)
    dialogue_hits = len(_NARRATIVE_DIALOGUE_RE.findall(body_hay))
    if dialogue_hits >= 3:
        scores["fiction_narrative"] += min(3.0, dialogue_hits * 0.85)

    # Image-only language courses often identify the language solely in the cover metadata.
    if re.search(r"\b(?:hindi|french|german|english|spanish|tamil|bengali|japanese|mandarin|russian|arabic)\b", header_hay) and re.search(
        r"student.?s? text|instructor.?s? manual|basic course|active introduction|language course|language training", header_hay
    ):
        scores["languages"] += 5
    return scores


def estimate_cognitive_load(probe: dict[str, Any], shelf: str, sample_text: str) -> float:
    """Estimate reading cognitive density in [1.0, 4.9] from structure, math/tech cues, and shelf."""
    base_by_shelf = {
        "fiction_narrative": 1.35,
        "languages": 1.45,
        "philosophy_mind": 1.75,
        "cs_ml": 2.55,
        "math_eng": 3.10,
        "academic_paper": 3.55,
        "nonbook_noise": 1.40,
    }
    load = base_by_shelf.get(shelf, 1.8)
    if probe.get("needs_ocr"):
        return round(max(1.1, min(3.0, load)), 2)

    low = sample_text.lower()
    # Formal math / proof / theoretical density
    math_hits = len(re.findall(
        r"\b(?:theorem|proof|lemma|corollary|q\.e\.d|hilbert|banach|eigenvalue|laplace|lyapunov|riccati|kalman|maxwell|gauss|variational|elbo|kl-divergence|kullback|stochastic|differential|integral|satz|beweis|vektorr|eigenwerte|post-newtonian|asymptotic)\b",
        low,
    ))
    eq_ops = len(re.findall(r"(?:<=|>=|->|\|\||grad_|sum_|lambda_|sigma_|omega_|epsilon_|theta_|[a-z]\^[0-9n]|\bO\([^)]+\))", sample_text))
    math_boost = min(1.05, math_hits * 0.11 + eq_ops * 0.06)

    # Academic citation / dense vocabulary boost
    cit_hits = len(_CITATION_BRACKET_RE.findall(sample_text)) + len(_ET_AL_RE.findall(sample_text))
    cit_boost = min(0.55, cit_hits * 0.06)

    words = re.findall(r"[a-zA-Z]{2,}", sample_text)
    long_word_ratio = (sum(1 for w in words if len(w) >= 8) / len(words)) if len(words) >= 30 else 0.0
    lex_boost = 0.0
    if long_word_ratio >= 0.28:
        lex_boost = 0.35
    elif long_word_ratio >= 0.20:
        lex_boost = 0.15
    elif long_word_ratio > 0 and long_word_ratio <= 0.11:
        lex_boost = -0.25

    # Light narrative / beginner language dampener
    light_cues = len(re.findall(r"\b(?:a1|a2|n5|beginner|novella|short\s+stories|kurze\s+geschichten|cuentos|quiet\s+hours|evening\s+notes)\b", low))
    light_adj = -min(0.40, light_cues * 0.18)

    # Dense page length slight boost
    pages = int(probe.get("pages") or 0)
    page_boost = 0.20 if pages >= 30 else (0.10 if pages >= 18 else 0.0)

    final = load + math_boost + cit_boost + lex_boost + light_adj + page_boost
    return round(max(1.0, min(4.9, final)), 2)


def _sigmoid(x: float) -> float:
    x = max(-12.0, min(12.0, x))
    return 1.0 / (1.0 + math.exp(-x))


def extract_structural_tags(probe: dict[str, Any]) -> dict[str, Any]:
    """Compute reusable structural evidence scores for both offline triage and Prism fusion."""
    fn = (probe.get("filename") or "")
    title = (probe.get("title") or "")
    meta_title = (probe.get("meta_title") or "")
    creator = (probe.get("creator") or "")
    producer = (probe.get("producer") or "")
    toc_preview = probe.get("toc_preview") or []
    toc_text = " ".join(str(x) for x in toc_preview)

    front_raw = probe.get("front_raw") or probe.get("front_digest") or ""
    early_matter = probe.get("early_matter") or ""
    body_raw = probe.get("body_raw") or probe.get("body_digest") or probe.get("front_digest") or ""
    end_raw = probe.get("end_raw") or probe.get("end_digest") or ""
    all_text = f"{front_raw}\n{early_matter}\n{body_raw}\n{end_raw}"
    front_head = f"{fn}\n{title}\n{meta_title}\n{front_raw}"
    front_zone = f"{front_head}\n{toc_text}"
    early_front_zone = f"{front_zone}\n{early_matter}"
    body_end_zone = f"{body_raw}\n{end_raw}"

    pages = int(probe.get("pages") or 0)
    body_avg = int(probe.get("body_avg_chars") or probe.get("avg_chars") or 0)
    aspect = float(probe.get("aspect_ratio") or 0.707)
    median_font = float(probe.get("median_font_size") or 0.0)
    bullet_ratio = float(probe.get("bullet_ratio") or 0.0)
    short_line_ratio = float(probe.get("short_line_ratio") or 0.0)
    two_col = float(probe.get("two_column_ratio") or 0.0)
    digit_ratio = float(probe.get("digit_ratio") or 0.0)
    needs_ocr = bool(probe.get("needs_ocr"))

    # --- Book evidence ---
    has_isbn = bool(_ISBN_RE.search(front_raw) or _ISBN_RE.search(end_raw))
    pub_hits = len(set(m.group(0).lower() for m in _PUBLISHER_RE.finditer(front_raw)))
    chap_hits = len(_CHAPTER_HEAD_RE.findall(all_text)) + len(_CHAPTER_HEAD_RE.findall(toc_text))
    has_toc = len(toc_preview) >= 2 or bool(_TOC_WORD_RE.search(front_raw))
    is_portrait = aspect < 1.10

    book_score = 0.0
    tags: list[str] = []
    if has_isbn:
        book_score += 3.2
        tags.append("has_isbn")
    if pub_hits >= 1:
        book_score += min(2.4, pub_hits * 1.1)
        tags.append("publisher_copyright")
    if chap_hits >= 2:
        book_score += min(2.6, 1.2 + chap_hits * 0.35)
        tags.append("has_chapters")
    elif chap_hits == 1:
        book_score += 0.9
    if has_toc:
        book_score += 1.4
        tags.append("has_toc")
    if is_portrait and body_avg >= 650 and median_font <= 14.5 and digit_ratio < 0.09 and bullet_ratio < 0.22:
        book_score += 1.5
        tags.append("book_prose_layout")
    if pages >= 40:
        book_score += 1.2
    elif pages >= 14:
        book_score += 0.6

    # --- Slide deck evidence ---
    slide_score = 0.0
    is_landscape = aspect >= 1.15
    meta_low = meta_title.lower()
    slide_creator = bool(_SLIDE_CREATOR_RE.search(f"{creator} {producer}")) or meta_low.endswith((".key", ".ppt", ".pptx"))
    slide_text_hits = len(_SLIDE_TEXT_RE.findall(all_text))

    if slide_creator:
        slide_score += 3.2
        tags.append("slide_creator")
    if is_landscape:
        tags.append("landscape")
        if body_avg < 650 or median_font >= 15.0 or bullet_ratio >= 0.25:
            slide_score += 3.0
            tags.append("landscape_sparse_slides")
        elif needs_ocr:
            slide_score += 2.6
            tags.append("landscape_scan")
        else:
            # Landscape WITH dense prose & normal book font (e.g. architecture essay book!)
            slide_score += 0.3
    if median_font >= 15.5 and body_avg < 700:
        slide_score += 2.2
        tags.append("large_slide_font")
    if short_line_ratio >= 0.78 and body_avg < 420 and median_font >= 14.5 and not has_isbn:
        slide_score += 2.2
        tags.append("sparse_short_slides")
    if bullet_ratio >= 0.30 and body_avg < 750:
        slide_score += 1.6
    if slide_text_hits >= 2 and body_avg < 750:
        slide_score += 2.0
    if re.search(r"\b(?:workshop\s+slides|lecture\s+slides|slide\s+deck)\b", f"{fn} {meta_title}".lower()):
        slide_score += 3.0
    # Protect genuine landscape books with ISBN/chapters and dense prose
    if has_isbn and body_avg >= 850 and (median_font == 0.0 or median_font <= 14.0) and bullet_ratio < 0.20:
        slide_score *= 0.25

    # --- Academic paper evidence ---
    paper_score = 0.0
    has_standalone_abstract = bool(_STANDALONE_ABSTRACT_RE.search(front_raw))
    has_refs_end = bool(_REFERENCES_HEAD_RE.search(end_raw))
    paper_id_hits = len(set(m.group(0).lower() for m in _PAPER_ID_RE.finditer(front_head)))
    venue_hits = len(set(m.group(0).lower() for m in _PAPER_VENUE_RE.finditer(f"{front_raw}\n{end_raw}")))
    has_acad_email = bool(_ACADEMIC_EMAIL_RE.search(front_raw))
    cit_brackets = len(_CITATION_BRACKET_RE.findall(body_raw)) + len(_CITATION_BRACKET_RE.findall(end_raw))
    et_al_hits = len(_ET_AL_RE.findall(body_raw)) + len(_ET_AL_RE.findall(end_raw))
    paper_sec_hits = len(set(m.group(0).strip().lower() for m in _PAPER_SECTION_RE.finditer(all_text)))

    if has_standalone_abstract:
        paper_score += 3.0
        tags.append("standalone_abstract")
    if has_refs_end:
        paper_score += 2.0
        tags.append("end_references")
    if paper_id_hits >= 1:
        paper_score += min(3.0, paper_id_hits * 1.6)
        tags.append("doi_or_arxiv")
    if venue_hits >= 1:
        paper_score += min(2.4, venue_hits * 1.2)
        tags.append("academic_venue")
    if has_acad_email:
        paper_score += 1.8
        tags.append("academic_email")
    if cit_brackets >= 4:
        paper_score += 1.4
    if et_al_hits >= 2:
        paper_score += 1.3
    if paper_sec_hits >= 2:
        paper_score += 1.0
    if two_col >= 0.5 and (has_standalone_abstract or has_refs_end or paper_id_hits >= 1 or et_al_hits >= 2):
        paper_score += 1.8
        tags.append("two_col_paper")
    if re.search(r"\b(?:dissertation\s+submitted|thesis\s+submitted|partial\s+fulfillment\s+of\s+the\s+requirements\s+for\s+the\s+degree|dissertation\s+committee)\b", front_raw, re.I):
        paper_score += 4.5
        tags.append("thesis_dissertation")
    if re.search(r"\breceived\s*:?\s*\d{1,2}\s+[a-z]+\s+\d{4}.*accepted\s*:?\s*\d{1,2}\s+[a-z]+\s+\d{4}", front_raw, re.I | re.S):
        paper_score += 2.8
        tags.append("journal_received_accepted")
    # Filename looks like arXiv ID (e.g. 2403.11284.pdf) or Nature/journal DOI slug
    if re.match(r"^(?:\d{4}\.\d{4,5}|[a-z]{2,4}[_\-][a-z]{2,4}[_\-]\d{4}|s\d{5}-\d{3}-\d{4,})", fn.lower()):
        paper_score += 1.4
    # Strong book safeguard: ISBN + chapters + NO standalone abstract/email/DOI -> textbook/book!
    if has_isbn and not has_standalone_abstract and not has_acad_email and paper_id_hits == 0:
        paper_score *= 0.25
    if pages > 85 and has_isbn:
        paper_score *= 0.30

    # --- Non-book admin/exam/financial/CV/legal/datasheet/spec/policy-report evidence ---
    cluster_scores: dict[str, float] = {}
    cluster_front_hits: dict[str, set[str]] = {}
    for cname, pats in _NOISE_CLUSTERS.items():
        # Policy reports and technical standards frequently place TOC/acknowledgments/errata on pages 5..16
        # after blank/cover/warning pages; other clusters score strictly against front_head + TOC.
        fzone = early_front_zone if cname in ("policy_report", "standards_spec") else front_zone
        m_front = _match_pattern_set(pats, fzone)
        m_body = _match_pattern_set(pats, body_end_zone)
        cluster_front_hits[cname] = m_front
        cscore = len(m_front) * 1.7 + len(m_body) * 0.9
        # High digit density reinforces financial / datasheet / exam / syllabus
        if cname in ("financial", "datasheet") and digit_ratio >= 0.09:
            cscore += 1.6
        if cname in ("syllabus", "exam_homework", "resume_cv") and short_line_ratio >= 0.50:
            cscore += 0.8
        cluster_scores[cname] = cscore

    # Structural confirmation for hardware datasheets: explicit "Datasheet" cover/title label + >=2 spec cues, no ISBN/chapters
    cover_head = f"{title}\n{meta_title}\n{front_raw[:500]}"
    if (
        not has_isbn
        and chap_hits == 0
        and re.search(r"\bdata\s*sheet\b", cover_head, re.I)
        and cluster_scores["datasheet"] >= 2.5
    ):
        cluster_scores["datasheet"] += 2.2

    # Structural confirmation for technical standards: RFC-2119 / ISO uppercase normative modals in mixed-case prose
    norm_modal_hits = len(_NORMATIVE_MODAL_RE.findall(body_end_zone))
    if not has_isbn and chap_hits == 0 and norm_modal_hits >= 4:
        cluster_scores["standards_spec"] += 3.2
        tags.append("normative_spec_prose")
    elif not has_isbn and norm_modal_hits >= 2 and cluster_scores["standards_spec"] >= 1.5:
        cluster_scores["standards_spec"] += 2.0
        tags.append("normative_spec_prose")

    # Structural confirmation for institutional/official policy reports: Executive Summary heading + convergent report cues, no chapters
    has_exec_summary = bool(_EXEC_SUMMARY_HEAD_RE.search(f"{front_raw}\n{early_matter}\n{toc_text}"))
    if has_exec_summary and chap_hits == 0 and len(cluster_front_hits["policy_report"]) >= 2:
        cluster_scores["policy_report"] += 2.8
        tags.append("executive_summary_report")
    elif has_exec_summary and chap_hits == 0 and cluster_scores["policy_report"] >= 2.4:
        cluster_scores["policy_report"] += 2.0
        tags.append("executive_summary_report")

    # Structural confirmation for corporate shareholder/investor letters: formal opening salutation + investor cues, no ISBN/chapters
    if not has_isbn and chap_hits == 0 and _SHAREHOLDER_SALUTATION_RE.search(front_raw):
        inv_cues = _match_pattern_set([_INVESTOR_LETTER_CUE_RE], f"{front_raw}\n{body_end_zone}")
        if len(inv_cues) >= 2:
            cluster_scores["financial"] += 3.2 + min(3.2, len(inv_cues) * 0.7)
            tags.append("shareholder_letter")

    top_noise_cluster = max(cluster_scores, key=lambda k: cluster_scores[k])
    noise_score = cluster_scores[top_noise_cluster]
    if noise_score >= 2.5:
        tags.append(f"noise_{top_noise_cluster}")
    # Protect real chaptered books (ISBN + chapters, or publisher + chapters) from domain-vocabulary
    # false positives (e.g., a book about hardware datasheets, annual reports, standards, or public policy).
    if chap_hits >= 2 and has_isbn and top_noise_cluster in ("datasheet", "standards_spec", "policy_report", "financial"):
        noise_score *= 0.30
    elif chap_hits >= 2 and pub_hits >= 1 and top_noise_cluster in ("datasheet", "standards_spec", "policy_report", "financial"):
        noise_score *= 0.35
    elif has_isbn and chap_hits >= 2 and noise_score < 5.0:
        noise_score *= 0.35

    return {
        "book_score": round(book_score, 2),
        "paper_score": round(paper_score, 2),
        "slide_score": round(slide_score, 2),
        "noise_score": round(noise_score, 2),
        "top_noise_cluster": top_noise_cluster,
        "has_isbn": has_isbn,
        "has_chapters": chap_hits >= 2,
        "has_standalone_abstract": has_standalone_abstract,
        "tags": tags[:10],
    }


def classify_probe(probe: dict[str, Any]) -> dict[str, Any]:
    """Deterministic multi-signal classifier for book vs non-book, shelf, and cognitive load."""
    fn = probe.get("filename") or ""
    title = probe.get("title") or probe.get("meta_title") or ""
    toc_text = " ".join(str(x) for x in (probe.get("toc_preview") or []))
    sample_text = "\n".join(
        x for x in (
            probe.get("front_raw") or probe.get("front_digest") or "",
            probe.get("body_raw") or probe.get("body_digest") or "",
            probe.get("end_raw") or probe.get("end_digest") or "",
        )
        if x
    )

    sig = extract_structural_tags(probe)
    book_score = sig["book_score"]
    paper_score = sig["paper_score"]
    slide_score = sig["slide_score"]
    noise_score = sig["noise_score"]
    needs_ocr = bool(probe.get("needs_ocr"))

    # Special handling for zero-text scanned PDFs:
    # Keep ambiguous portrait scans as book candidates for Document AI OCR,
    # but reject explicit nonbook scans (invoice/receipt/syllabus/etc.) or 16:9 landscape slide image exports.
    if needs_ocr:
        fn_meta = re.sub(r"[_\-.]+", " ", f"{fn} {probe.get('meta_title') or ''}")
        explicit_nonbook_scan = bool(_SCAN_NONBOOK_FN_RE.search(fn_meta))
        landscape_slide_scan = float(probe.get("aspect_ratio") or 0.707) >= 1.25
        if explicit_nonbook_scan or landscape_slide_scan:
            return {
                "is_book": False,
                "is_book_prob": 0.12,
                "shelf": "nonbook_noise",
                "cognitive_load": 1.2,
            }
        shelf_scores = _score_shelves(title, fn, toc_text, fn_meta)
        best_shelf = max(shelf_scores, key=lambda k: shelf_scores[k])
        if shelf_scores[best_shelf] < 1.0:
            best_shelf = "fiction_narrative"
        return {
            "is_book": True,
            "is_book_prob": 0.68,
            "shelf": best_shelf,
            "cognitive_load": estimate_cognitive_load(probe, best_shelf, fn_meta),
        }

    # Official forms, budgets and standards can have a book-length table of contents.
    # Require identifying language in the opening, not an incidental reference in prose.
    opening = " ".join((probe.get("front_raw") or probe.get("front_digest") or "").split())[:700]
    if not sig["has_isbn"] and (
        re.match(r"RFC\s+\d{3,5}\b", opening, re.I)
        or re.search(r"\binstructions for forms? [A-Z0-9-]+.*(?:revenue code|tax year|tax return)", opening, re.I)
        or (re.search(r"government of|finance ministry|ministry of finance", opening, re.I)
            and re.search(r"budget (?:at a glance|estimates|speech|[0-9-]+ speech)", opening, re.I))
        or (re.search(r"class [IVX0-9-]+ ?\(code no", opening, re.I)
            and re.search(r"senior secondary|course structure|curriculum", opening, re.I))
    ):
        return {"is_book": False, "is_book_prob": 0.08, "shelf": "nonbook_noise", "cognitive_load": 1.4}

    # Decide between book, academic_paper, and nonbook_noise
    nonbook_strongest = max(paper_score, slide_score, noise_score)

    # Clear slide deck or admin/exam/financial/legal/CV/datasheet noise
    if slide_score >= 3.0 and slide_score >= book_score + 0.6:
        prob = round(_sigmoid(book_score - slide_score - 0.8), 3)
        return {
            "is_book": False,
            "is_book_prob": min(0.28, prob),
            "shelf": "nonbook_noise",
            "cognitive_load": 1.3,
        }

    if noise_score >= 3.0 and noise_score >= book_score + 0.4:
        prob = round(_sigmoid(book_score - noise_score - 0.7), 3)
        return {
            "is_book": False,
            "is_book_prob": min(0.25, prob),
            "shelf": "nonbook_noise",
            "cognitive_load": 1.4,
        }

    if paper_score >= 3.4 and paper_score >= book_score + 0.5:
        prob = round(_sigmoid(book_score - paper_score - 0.5), 3)
        return {
            "is_book": False,
            "is_book_prob": min(0.35, prob),
            "shelf": "academic_paper",
            "cognitive_load": estimate_cognitive_load(probe, "academic_paper", sample_text),
        }

    # Otherwise it's a book — compute calibrated probability and best shelf
    margin = (book_score + 1.4) - nonbook_strongest
    is_book_prob = round(max(0.52, min(0.98, _sigmoid(margin * 0.75))), 3)

    shelf_scores = _score_shelves(title, fn, toc_text, sample_text)
    # Disambiguate math_eng vs cs_ml vs languages vs philosophy_mind vs fiction_narrative
    best_shelf = max(shelf_scores, key=lambda k: shelf_scores[k])
    if shelf_scores[best_shelf] < 1.2:
        best_shelf = "fiction_narrative"

    load = estimate_cognitive_load(probe, best_shelf, sample_text)
    return {
        "is_book": True,
        "is_book_prob": is_book_prob,
        "shelf": best_shelf,
        "cognitive_load": load,
    }


def fuse_prism_triage(
    probe: dict[str, Any],
    p_book: float,
    shelf: str,
    load: float,
) -> dict[str, Any]:
    """Calibrate and guard a live Sarvam Prism triage prediction with deterministic structural invariants."""
    if shelf in VALID_SHELVES:
        shelf_clean = shelf
    elif p_book >= 0.45:
        off_shelf = classify_probe(probe)["shelf"]
        shelf_clean = off_shelf if off_shelf in VALID_BOOK_SHELVES else "fiction_narrative"
    else:
        shelf_clean = "nonbook_noise"
    sig = extract_structural_tags(probe)
    needs_ocr = bool(probe.get("needs_ocr"))

    # 1. Zero-text scan invariant: preserve ambiguous portrait scans for OCR, reject explicit nonbook/landscape-slide scans
    if needs_ocr:
        fn_meta = re.sub(r"[_\-.]+", " ", f"{probe.get('filename') or ''} {probe.get('meta_title') or ''}")
        if _SCAN_NONBOOK_FN_RE.search(fn_meta) or float(probe.get("aspect_ratio") or 0.707) >= 1.25:
            return {"is_book": False, "is_book_prob": min(round(p_book, 3), 0.18), "shelf": "nonbook_noise", "cognitive_load": 1.2}
        off = classify_probe(probe)
        if p_book < 0.55 or shelf_clean in VALID_NONBOOK_SHELVES or off["shelf"] == "languages":
            return {
                "is_book": True,
                "is_book_prob": max(round(p_book, 3), 0.65),
                "shelf": off["shelf"],
                "cognitive_load": round(max(1.0, min(4.9, load)), 2),
            }

    # 2. Unmistakable slide deck guard (PowerPoint/Keynote/Beamer + landscape + sparse text)
    if sig["slide_score"] >= 4.5 and sig["book_score"] < 2.5:
        p_book = min(p_book, 0.15)
        shelf_clean = "nonbook_noise"

    # 3. Unmistakable admin/exam/invoice/legal/CV/datasheet/spec/report/letter guard when no chaptered book structure exists
    if sig["noise_score"] >= 5.5 and not sig["has_chapters"]:
        if (not sig["has_isbn"] and sig["noise_score"] >= sig["book_score"] + 1.2) or (
            sig["top_noise_cluster"] == "policy_report" and sig["noise_score"] >= sig["book_score"] + 1.5
        ):
            p_book = min(p_book, 0.18)
            shelf_clean = "nonbook_noise"

    # 4. Unmistakable standalone research paper guard (Abstract + References + DOI/venue/2-col, no ISBN)
    if sig["paper_score"] >= 6.0 and not sig["has_isbn"] and sig["has_standalone_abstract"]:
        p_book = min(p_book, 0.28)
        shelf_clean = "academic_paper"

    # 5. Protect real ISBN+chapters books from borderline Prism false rejection
    if sig["has_isbn"] and sig["has_chapters"] and sig["slide_score"] < 2.5 and sig["noise_score"] < 3.0 and not sig["has_standalone_abstract"]:
        if p_book >= 0.32 and shelf_clean in VALID_BOOK_SHELVES:
            p_book = max(p_book, 0.68)

    is_book = (p_book >= 0.45) and (shelf_clean not in VALID_NONBOOK_SHELVES)
    final_shelf = shelf_clean if is_book else ("academic_paper" if shelf_clean == "academic_paper" else "nonbook_noise")
    if is_book and final_shelf not in VALID_BOOK_SHELVES:
        final_shelf = classify_probe(probe)["shelf"]

    return {
        "is_book": is_book,
        "is_book_prob": round(max(0.0, min(1.0, p_book)), 3),
        "shelf": final_shelf,
        "cognitive_load": round(max(1.0, min(5.0, load)), 2),
    }


# =============================================================================
# 4. Duplicate & Near-Duplicate Detection with Canonical Selection
# =============================================================================

_SERIES_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("vol", re.compile(r"\b(?:vol(?:ume)?|band|tome|tomo)\.?\s*(\d+|[ivx]+)\b", re.I)),
    ("part", re.compile(r"\b(?:part|teil|partie|parte)\s*(\d+|[ivx]+)\b", re.I)),
    ("cefr", re.compile(r"\b(a1|a2|b1|b2|c1|c2|n1|n2|n3|n4|n5)\b", re.I)),
    ("edition", re.compile(r"\b(\d+)(?:st|nd|rd|th)\s+ed(?:ition)?\b|\bedition\s+(\d+)\b", re.I)),
    ("lecture", re.compile(r"\b(?:lecture|week|lab|hw|homework|assignment|vorlesung|chap(?:ter)?)[_\s\-]*(\d+)\b", re.I)),
]


def _extract_series_tokens(probe: dict[str, Any]) -> dict[str, str]:
    hay = re.sub(r"[_\-]+", " ", f"{probe.get('filename') or ''} {probe.get('title') or ''}")
    out: dict[str, str] = {}
    for key, pat in _SERIES_PATTERNS:
        m = pat.search(hay)
        if m:
            val = next((g for g in m.groups() if g), "")
            if val:
                out[key] = val.lower()
    return out


def _has_conflicting_series(a: dict[str, str], b: dict[str, str]) -> bool:
    for key in a:
        if key in b and a[key] != b[key]:
            return True
    return False


def _canonical_rank_key(probe: dict[str, Any], preferred_ids: set[str]) -> tuple[Any, ...]:
    """Higher tuple = better canonical representative among duplicates."""
    pid = probe.get("id") or ""
    fn = probe.get("filename") or ""
    has_preferred = 1 if pid in preferred_ids else 0
    is_digital = 0 if probe.get("needs_ocr") else 1
    has_toc = 1 if (probe.get("toc_raw") or probe.get("toc_preview")) else 0
    clean_fn = 0 if _COPY_FILENAME_MARKER_RE.search(fn) else 1
    has_meta = (1 if is_meaningful_meta_title(probe.get("meta_title") or "") else 0) + (
        1 if is_meaningful_author(probe.get("meta_author") or "") else 0
    )
    # Prefer shorter/cleaner filename and lexicographically earlier path on ties
    return (
        has_preferred,
        is_digital,
        clean_fn,
        has_toc,
        has_meta,
        -len(fn),
        # Invert path ordering via negative ord tuple fallback? Simpler: handle tie-break cleanly
    )


def _shingle_similarity(a: set[int], b: set[int]) -> tuple[float, float]:
    if not a or not b:
        return 0.0, 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0, 0.0
    union = len(a | b)
    jaccard = inter / union
    containment = inter / min(len(a), len(b))
    return jaccard, containment


def assign_duplicates(
    probed: list[dict[str, Any]],
    *,
    preferred_ids: set[str] | None = None,
) -> None:
    """In-place assign `duplicate_of` (and `duplicate_reason`) on probed PDFs with canonical selection.

    Detects:
    - Exact byte duplicates (via exact_fingerprint / sha256_head)
    - Near-exact content duplicates (re-saved, re-compressed, mirror copy with +/- cover/watermark pages)
    while guarding against merging distinct volumes, CEFR/JLPT levels, editions, same-author works,
    or distinct zero-text scans.
    """
    pref = preferred_ids or set()
    # Deterministic sort: strongest canonical candidate first; tie-break by filename/path ascending
    ordered = sorted(
        probed,
        key=lambda pr: (
            tuple(-x for x in _canonical_rank_key(pr, pref)),
            (pr.get("filename") or "").lower(),
            str(pr.get("path") or ""),
        ),
    )

    seen_exact: dict[str, str] = {}
    canonicals: list[tuple[dict[str, Any], set[int], dict[str, str]]] = []

    for pr in ordered:
        pr["duplicate_of"] = None
        pr["duplicate_reason"] = None

        # Layer 1: Exact byte fingerprint
        fp = pr.get("exact_fingerprint") or pr.get("sha256_head") or ""
        if fp and fp in seen_exact:
            pr["duplicate_of"] = seen_exact[fp]
            pr["duplicate_reason"] = "exact_bytes"
            continue

        # Layer 2: Near-duplicate text-shingle match (digital text only; never empty/0-text scans!)
        shingles = set(pr.get("text_shingles") or [])
        series = _extract_series_tokens(pr)
        pages = int(pr.get("pages") or 0)
        matched_id: str | None = None

        if not pr.get("needs_ocr") and len(shingles) >= 25:
            for c_pr, c_shingles, c_series in canonicals:
                if len(c_shingles) < 25:
                    continue
                c_pages = int(c_pr.get("pages") or 0)
                if abs(pages - c_pages) > max(3, int(0.10 * max(pages, c_pages))):
                    continue
                jacc, cont = _shingle_similarity(shingles, c_shingles)
                if _has_conflicting_series(series, c_series):
                    if jacc >= 0.92:
                        matched_id = c_pr["id"]
                        break
                    continue
                if jacc >= 0.65 or (cont >= 0.80 and jacc >= 0.52):
                    matched_id = c_pr["id"]
                    break

        if matched_id:
            pr["duplicate_of"] = matched_id
            pr["duplicate_reason"] = "content_near_duplicate"
        else:
            if fp:
                seen_exact[fp] = pr["id"]
            canonicals.append((pr, shingles, series))
