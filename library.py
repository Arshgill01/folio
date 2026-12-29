"""Non-destructive local PDF library index (SQLite), cover/page renderer, chapter unitizer, and Markdown memory export."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import pymupdf as fitz
from PIL import Image

import sarvam as sv
import triage as tr
import chapter_search
import epub_reader

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".Trash", "Library", ".folio", ".cache"}
SKIP_TOC_RE = re.compile(
    r"^((?:book\s+)?cover\b|half[- ]?title|title\s*page|copyright|contents|table of contents|preface|foreword|index|"
    r"bibliography|references|acknowledg|about the|glossary|dedication|appendix|colophon|list of )",
    re.I,
)

# Simple in-memory LRU cache for rendered PDF page PNGs (sub-5ms repeat page turns)
_PAGE_CACHE: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
_PAGE_CACHE_MAX = 48


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "book").strip().lower()).strip("-")
    return s[:64] or "book"


def _short_id(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]


def _sha256_head(path: Path) -> str:
    h = hashlib.sha256()
    st = path.stat()
    h.update(str(st.st_size).encode("utf-8"))
    with path.open("rb") as f:
        h.update(f.read(256 * 1024))
    return h.hexdigest()[:20]


_UPLOAD_HASH_TAIL_RE = re.compile(r"[\s_\-]+[0-9a-f]{16,64}$", re.I)


def _clean_filename_title(filename: str) -> str:
    return tr.clean_filename_title(filename)


def _clean_filtered_title(filename: str, fallback_title: str = "") -> str:
    """Clean a reader's original filename for filtered items, stripping any internal upload digest."""
    raw = (filename or fallback_title or "Document").strip()
    stem = Path(raw).stem if re.search(r"\.[a-z0-9]{2,5}$", raw, re.I) else raw
    stem = _UPLOAD_HASH_TAIL_RE.sub("", stem).strip(" -._")
    cleaned = tr.clean_filename_title(f"{stem}.pdf")
    cleaned = _UPLOAD_HASH_TAIL_RE.sub("", cleaned).strip(" -._")
    return cleaned or raw


def _describe_filter_reason(row: dict[str, Any]) -> str:
    """Return a short plain reason explaining why a document was kept off the main book shelf."""
    if row.get("user_override") == "hide":
        return "Hidden by you"
    hay = " ".join(
        str(row.get(k) or "")
        for k in ("filename", "title", "front_digest", "toc_json")
    )
    if row.get("shelf") == "academic_paper":
        if re.search(r"\b(?:dissertation|thesis)\b", hay, re.I):
            return "Thesis or dissertation"
        return "Research paper"
    if re.search(
        r"\b(?:syllabus|curriculum|course\s+structure|credit\s+structure|senior\s+secondary|modulhandbuch|plan\s+de\s+estudios|programme\s+du\s+cours)\b|(?:पाठ्यक्रम)",
        hay,
        re.I,
    ):
        return "Course syllabus"
    if re.search(r"\b(?:seating\s+plan|invigilator|admit\s+card|hall\s+ticket)\b", hay, re.I):
        return "Exam seating plan"
    if re.search(
        r"\b(?:question\s+paper|midsem|mid-semester|end-semester|homework|assignment\s+\d*|grading\s+rubric|klausur|examen\s+final)\b",
        hay,
        re.I,
    ):
        return "Exam or assignment sheet"
    if re.search(
        r"\b(?:workshop\s+slides|lecture\s+slides|slide\s+deck|slides?\b|deck\b|presentation|vorlesung|folie\s+\d+)\b|\.(?:key|pptx?)\b",
        hay,
        re.I,
    ):
        return "Slide deck"
    if re.search(
        r"\b(?:request\s+for\s+comments|rfc\s*\d{3,5}|standards\s+track|normative\s+references|w3c\s+recommendation|iso/iec|technical\s+specification)\b",
        hay,
        re.I,
    ):
        return "Technical specification"
    if re.search(
        r"\b(?:data\s*sheet|electrical\s+characteristics|absolute\s+maximum\s+ratings|pinout)\b",
        hay,
        re.I,
    ):
        return "Hardware datasheet"
    if re.search(
        r"\b(?:invoice|receipt|bank\s+statement|account\s+statement|payslip|salary\s+slip|tax\s+return|instructions\s+for\s+forms?|form\s+1040|form\s+16)\b",
        hay,
        re.I,
    ):
        return "Form or statement"
    if re.search(
        r"\b(?:budget\s+speech|budget\s+at\s+a\s+glance|annual\s+report|form\s+10-k|shareholders|stockholders)\b",
        hay,
        re.I,
    ):
        return "Financial or budget report"
    if re.search(
        r"\b(?:executive\s+summary|policy\s+brief|white\s+paper|working\s+group|task\s+force|technical\s+report|national\s+strategy)\b",
        hay,
        re.I,
    ):
        return "Report or white paper"
    if re.search(
        r"\b(?:master\s+services\s+agreement|non-disclosure|lease\s+agreement|terms\s+of\s+service|privacy\s+policy|indemnification|governing\s+law)\b",
        hay,
        re.I,
    ):
        return "Legal document"
    if re.search(r"\b(?:curriculum\s+vitae|lebenslauf|resume|cv)\b", hay, re.I):
        return "Resume or CV"
    if re.search(r"\b(?:boarding\s+pass|electronic\s+ticket|itinerary|pnr)\b", hay, re.I):
        return "Ticket or itinerary"
    if re.search(r"\b(?:laboratory\s+report|pathology|patient\s+name)\b", hay, re.I):
        return "Medical report"
    if re.search(r"\b(?:user\s+manual|owner'?s\s+manual|instruction\s+booklet|troubleshooting\s+guide)\b", hay, re.I):
        return "Product manual"
    if row.get("needs_ocr"):
        return "Scanned document"
    return "Reference document"


def _extract_cover_title_from_page(page: fitz.Page) -> str:
    """Extract the largest prominent title lines from page 1 when PDF metadata is blank or cryptic."""
    return tr.extract_cover_title_from_page(page)


def _is_meaningful_meta_title(meta_title: str) -> bool:
    return tr.is_meaningful_meta_title(meta_title)


def _offline_triage(probe: dict[str, Any]) -> dict[str, Any]:
    """Deterministic multi-signal fallback when SARVAM_API_KEY is absent."""
    return tr.classify_probe(probe)


def _offline_rank_chapters(query: str, candidates: list[dict[str, Any]]) -> list[tuple[str, float]]:
    import ranking as rk

    return rk.rank_candidates_offline(query, candidates)


def compute_next_interval_days(depth_score: float, has_misconception: bool, prev_days: int = 0) -> int:
    if has_misconception or depth_score < 1.5:
        return 1
    if depth_score < 2.5:
        return max(2, int(round(max(1, prev_days) * 1.4)))
    if depth_score < 3.4:
        return max(4, int(round(max(2, prev_days) * 2.1)))
    return max(7, int(round(max(3, prev_days) * 2.7)))


_STRIP_GLYPHS_RE = re.compile(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0b\x0c\x0e-\x1f]")
_LATIN_LIGATURES = str.maketrans({
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
})
_FOLIO_NUM_RE = re.compile(r"^(?:page\s*)?[\[\(—–\-]*\s*(?:\d{1,4}|[ivxlcdm]{1,8})\s*[\]\)—–\-.\s]*$", re.I)
_SENT_END_RE = re.compile(r"[.!?…।॥。！？][”’\"'\)\]]*\s*$")
_SENT_BREAK_RE = re.compile(r"([.!?…।॥。！？]+[”’\"'\)\]]*)(?=\s|$)")
_CONTINUATION_ABBREV = frozenset({
    "mr", "mrs", "ms", "dr", "prof", "st", "sr", "jr", "rev", "hon",
    "gen", "col", "capt", "lt", "sgt", "etc", "vs", "eg", "ie", "no", "fig", "vol", "pp", "p",
})
_DROPCAP_RE = re.compile(r"^[‘“\"'(\[]?[A-Z]$")
_MONO_FONT_RE = re.compile(
    r"(?:mono|cour|tt\d|sftt|cmtt|consol|menlo|fira|code|typewriter|inconsolata|lucida\s*console)",
    re.I,
)
_BULLET_GLYPH_RE = re.compile(r"^[•◦▪▸►]\s*")
_LIST_ITEM_RE = re.compile(r"^(?:[-–*]\s+\S|\(\d+\)\s+\S|\d+\.\s+[A-Z]|\[\d+\]\s+\S)")
_URL_TAIL_RE = re.compile(r"(?:https?://|www\.)\S*[/.\-_~=&?]$", re.I)


def _normalize_latin_ligatures(text: str, *, keep_trailing_shy: bool = False) -> str:
    """Replace Latin presentation-form ligatures and soft hyphens without touching Indic scripts."""
    if not text:
        return ""
    s = text.translate(_LATIN_LIGATURES)
    if "\u00ad" in s:
        if keep_trailing_shy:
            ends_shy = s.rstrip().endswith("\u00ad")
            s = s.replace("\u00ad", "")
            if ends_shy:
                s = s.rstrip() + "\u00ad"
        else:
            s = s.replace("\u00ad", "")
    return s


def _is_verse_block(
    lines: list[dict[str, Any]],
    col_stat: tuple[float, float, float],
    indent_thresh: float,
) -> bool:
    """Return True when a multi-line non-mono block has intentional hard line breaks (verse/centered)."""
    if len(lines) < 2:
        return False
    col_left, col_right, _ = col_stat
    col_w = max(20.0, col_right - col_left)
    if col_w < 80.0:
        return False

    hard_breaks = 0
    nonfinal_max_x1 = 0.0
    for i in range(len(lines) - 1):
        ln = lines[i]
        nxt = lines[i + 1]
        lt = ln["text"]
        nt = nxt["text"]
        if lt.endswith(("-", "\u00ad")) or _URL_TAIL_RE.search(lt):
            return False
        nonfinal_max_x1 = max(nonfinal_max_x1, ln["box_x1"])
        first_word = nt.split()[0] if nt.split() else nt
        avg_cw = max(2.0, (nxt["box_x1"] - nxt["flow_x0"]) / max(1, len(nt)))
        est_fit = ln["box_x1"] + (len(first_word) + 1) * avg_cw
        if est_fit < col_right - 0.06 * col_w and ln["box_x1"] < col_right - 0.08 * col_w:
            hard_breaks += 1

    all_indented = min(ln["flow_x0"] for ln in lines) >= col_left + indent_thresh
    all_centered = all(
        ln["box_x0"] >= col_left + 0.06 * col_w
        and ln["box_x1"] <= col_right - 0.06 * col_w
        and abs((ln["box_x0"] - col_left) - (col_right - ln["box_x1"])) <= 0.10 * col_w
        for ln in lines
    )
    n_pairs = len(lines) - 1
    if len(lines) == 2:
        return hard_breaks == 1 and (
            all_centered or (all_indented and nonfinal_max_x1 <= col_right - 0.15 * col_w)
        )
    if hard_breaks == n_pairs:
        return True
    if all_indented and hard_breaks >= max(2, int(n_pairs * 0.6 + 0.5)):
        cap_lines = sum(1 for ln in lines if ln["text"].lstrip("‘“\"'([")[:1].isupper())
        if cap_lines >= len(lines) * 0.7:
            return True
    return False


def _first_sentence_remainder(text: str, max_words: int = 60) -> str:
    """Extract the remainder of a sentence from the start of the next page's first body paragraph."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    for m in _SENT_BREAK_RE.finditer(cleaned):
        end_idx = m.end()
        punct = m.group(1)
        if punct.startswith(".") and not punct.startswith(".."):
            before = cleaned[:m.start()]
            tok = re.search(r"([A-Za-z]+)$", before)
            if tok:
                w = tok.group(1)
                if w.lower() in _CONTINUATION_ABBREV or (len(w) == 1 and w.isupper()):
                    continue
        candidate = cleaned[:end_idx].strip()
        if len(candidate.split()) <= max_words:
            return candidate
        break
    words = cleaned.split()
    if len(words) <= max_words:
        return cleaned
    return " ".join(words[:max_words]).rstrip(",;:") + "…"


def _join_wrapped_lines(prev_text: str, next_text: str, *, is_mono: bool = False) -> str:
    """Join two wrapped lines within a paragraph, repairing line-wrap hyphens cleanly."""
    if is_mono:
        return f"{prev_text}\n{next_text}"
    if prev_text.endswith("\u00ad"):
        return prev_text[:-1].rstrip() + next_text
    if prev_text.endswith("-") and not prev_text.endswith(("--", " -")):
        m_prev = re.search(r"([A-Za-z0-9]+)-$", prev_text)
        m_next = re.match(r"^([A-Za-z]+)", next_text)
        if m_prev and m_next:
            prefix = m_prev.group(1)
            suffix = m_next.group(1)
            keep_hyphen = (
                next_text[0].isupper()
                or any(ch.isdigit() for ch in prefix)
                or prefix.isupper()
                or len(prefix) == 1
                or (prefix.lower() == "self" and not suffix.lower().startswith(("ish", "less", "same")))
                or (
                    prefix.lower() in {"well", "high", "cross", "quasi", "multi", "non"}
                    and len(suffix) >= 3
                    and not suffix.lower().startswith(("er", "est", "ing", "ed", "ly", "ness", "sense", "tipl"))
                )
            )
            if keep_hyphen:
                return prev_text + next_text
            return prev_text[:-1] + next_text
    if _URL_TAIL_RE.search(prev_text) and next_text and not next_text[0].isspace():
        return prev_text + next_text
    return f"{prev_text} {next_text}"


def _order_column_lines(lines: list[dict[str, Any]], pw: float) -> list[dict[str, Any]]:
    """Order lines in reading order, reading paired columns down between full-width headings."""
    ordered = sorted(lines, key=lambda ln: (round(ln["line_y0"], 1), ln["box_x0"]))
    mid = pw / 2.0
    out: list[dict[str, Any]] = []
    band: list[dict[str, Any]] = []
    band_seq = 0
    for ln in [*ordered, None]:
        if ln is not None and (ln["box_x1"] <= mid - 3.0 or ln["box_x0"] >= mid + 3.0):
            band.append(ln)
            continue
        left = [x for x in band if x["box_x0"] < mid]
        right = [x for x in band if x["box_x0"] >= mid]
        left_max_w = max((x["box_x1"] - x["box_x0"] for x in left), default=0.0)
        right_max_w = max((x["box_x1"] - x["box_x0"] for x in right), default=0.0)
        if (
            min(len(left), len(right)) >= 2
            and left_max_w >= 0.08 * pw
            and right_max_w >= 0.08 * pw
            and max(left[0]["line_y0"], right[0]["line_y0"]) < min(left[-1]["line_y0"], right[-1]["line_y0"])
        ):
            band_seq += 1
            for x in left:
                x["col_id"] = (band_seq, 0)
                out.append(x)
            for x in right:
                x["col_id"] = (band_seq, 1)
                out.append(x)
        else:
            for x in band:
                x["col_id"] = (0, 0)
                out.append(x)
        band = []
        if ln is not None:
            ln["col_id"] = (0, 0)
            out.append(ln)
    return out


def _extract_page_elements(pg: fitz.Page) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract normalized spatial body paragraph blocks (<2ms via PyMuPDF) + clean page paragraphs.

    Uses line-level geometry to preserve reading order across columns, reattach ornamental drop-caps,
    split indented or spaced paragraphs, repair line-wrap hyphens, and strip margin headers/footers
    while keeping stable 1-to-1 PDF bounding boxes on body_blocks for bookmarks and unfold highlights.
    """
    pw = float(pg.rect.width or 1.0)
    ph = float(pg.rect.height or 1.0)
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    blocks = pg.get_text("dict", flags=flags).get("blocks", [])

    raw_lines: list[dict[str, Any]] = []
    for b in blocks:
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            raw_concat = "".join(str(s.get("text", "")) for s in spans)
            sanitized = _normalize_latin_ligatures(_STRIP_GLYPHS_RE.sub("", raw_concat), keep_trailing_shy=True)
            trailing_space = bool(sanitized and sanitized[-1].isspace())
            clean = " ".join(sanitized.split()).strip()
            if not clean:
                continue
            x0, y0, x1, y1 = (float(v) for v in ln["bbox"])
            lh = max(1.0, y1 - y0)
            weighted_sz: dict[float, int] = {}
            max_sz = 0.0
            nonspace_chars = 0
            mono_chars = 0
            for s in spans:
                st = _STRIP_GLYPHS_RE.sub("", str(s.get("text", ""))).strip()
                if not st:
                    continue
                sz = float(s.get("size") or lh)
                max_sz = max(max_sz, sz)
                rsz = round(sz * 2.0) / 2.0
                weighted_sz[rsz] = weighted_sz.get(rsz, 0) + len(st)
                nonspace_chars += len(st)
                if _MONO_FONT_RE.search(str(s.get("font", ""))):
                    mono_chars += len(st)
            dom_sz = max(weighted_sz.items(), key=lambda kv: kv[1])[0] if weighted_sz else max(1.0, max_sz or lh)
            raw_lines.append(
                {
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                    "box_x0": x0,
                    "box_y0": y0,
                    "box_x1": x1,
                    "box_y1": y1,
                    "line_y0": y0,
                    "line_y1": y1,
                    "flow_x0": x0,
                    "lh": lh,
                    "size": dom_sz,
                    "max_size": max(dom_sz, max_sz),
                    "is_mono": nonspace_chars > 0 and mono_chars == nonspace_chars,
                    "raw_trailing_space": trailing_space,
                    "text": clean,
                }
            )

    if not raw_lines:
        return [], []

    central = [ln for ln in raw_lines if 0.10 * ph <= ln["y0"] <= 0.84 * ph and len(ln["text"]) >= 3]
    sample_pool = central or raw_lines
    sz_hist: dict[float, int] = {}
    for ln in sample_pool:
        sz_hist[ln["size"]] = sz_hist.get(ln["size"], 0) + len(ln["text"])
    body_size = max(sz_hist.items(), key=lambda kv: kv[1])[0]
    body_lhs = sorted(ln["lh"] for ln in sample_pool if abs(ln["size"] - body_size) <= 1.5)
    body_lh = body_lhs[len(body_lhs) // 2] if body_lhs else body_size * 1.2

    # Group lines into approximate horizontal baseline rows for margin header/footer filtering
    by_y = sorted(raw_lines, key=lambda ln: (ln["y0"], ln["x0"]))
    rows: list[list[dict[str, Any]]] = []
    for ln in by_y:
        if rows:
            prev_row = rows[-1]
            ry0 = min(x["y0"] for x in prev_row)
            ry1 = max(x["y1"] for x in prev_row)
            min_h = max(1.0, min(ry1 - ry0, ln["lh"]))
            if abs(ln["y0"] - ry0) <= 0.45 * min_h or abs(ln["y1"] - ry1) <= 0.45 * min_h:
                prev_row.append(ln)
                continue
        rows.append([ln])

    kept_rows: list[list[dict[str, Any]]] = []
    n_rows = len(rows)
    is_cover = pg.number == 0 and n_rows <= 6
    for r_idx, row in enumerate(rows):
        row_sorted = sorted(row, key=lambda x: x["x0"])
        ry0 = min(x["y0"] for x in row_sorted)
        ry1 = max(x["y1"] for x in row_sorted)
        ypct = ry0 / ph * 100.0
        y1pct = ry1 / ph * 100.0
        rmax_sz = max(x["max_size"] for x in row_sorted)
        rtext = " ".join(x["text"] for x in row_sorted).strip()
        alpha = sum(1 for c in rtext if c.isalpha())
        max_hgap = max(
            (row_sorted[i + 1]["x0"] - row_sorted[i]["x1"] for i in range(len(row_sorted) - 1)),
            default=0.0,
        )
        has_folio_seg = any(_FOLIO_NUM_RE.fullmatch(x["text"]) for x in row_sorted)
        is_split_margin = len(row_sorted) >= 2 and (max_hgap >= 0.12 * pw or has_folio_seg)

        if r_idx == 0 and ypct < 10.0 and y1pct < 12.8 and (n_rows == 1 or rmax_sz < 1.28 * body_size):
            next_ry0 = min(x["y0"] for x in rows[1]) if n_rows >= 2 else ph
            gap_below = next_ry0 - ry1
            if _FOLIO_NUM_RE.fullmatch(rtext) and (n_rows == 1 or gap_below >= 0.45 * body_lh):
                continue
            if not is_cover and is_split_margin and has_folio_seg and len(rtext) <= 120 and (n_rows == 1 or gap_below >= 0.45 * body_lh):
                continue
            if n_rows >= 2 and not is_cover:
                if (
                    alpha >= 3
                    and rtext.upper() == rtext
                    and len(rtext) <= 115
                    and gap_below >= 0.75 * body_lh
                    and (rmax_sz <= 0.95 * body_size or gap_below >= 1.1 * body_lh)
                ):
                    continue
                if is_split_margin and len(rtext) <= 120 and gap_below >= 0.65 * body_lh:
                    continue
                if ypct < 8.6 and len(rtext) <= 115 and gap_below >= 0.75 * body_lh and (
                    (rmax_sz <= 0.92 * body_size and not _SENT_END_RE.search(rtext))
                    or "|" in rtext
                    or (
                        not _SENT_END_RE.search(rtext)
                        and ("www." in rtext.lower() or "http://" in rtext.lower() or "https://" in rtext.lower())
                    )
                    or (
                        not _SENT_END_RE.search(rtext)
                        and re.match(r"^(?:chapter|section|part)\s+[\divxlcdm]+\b", rtext, re.I)
                    )
                ):
                    continue

        if r_idx == n_rows - 1 and (ypct >= 84.0 or y1pct >= 91.0):
            prev_ry1 = max(x["y1"] for x in rows[r_idx - 1]) if n_rows >= 2 else 0.0
            gap_above = ry0 - prev_ry1
            if _FOLIO_NUM_RE.fullmatch(rtext) and (n_rows == 1 or gap_above >= 0.45 * body_lh):
                continue
            if not is_cover and is_split_margin and has_folio_seg and len(rtext) <= 110 and (n_rows == 1 or gap_above >= 0.45 * body_lh):
                continue
            if n_rows >= 2 and not is_cover:
                has_domain = bool(re.search(r"\.(?:com|org|net|edu|io)\b", rtext, re.I))
                if (
                    (ypct >= 90.0 or y1pct >= 92.0)
                    and gap_above >= 0.85 * body_lh
                    and len(rtext) < 45
                    and (rmax_sz <= 0.92 * body_size or gap_above >= 1.25 * body_lh)
                    and not re.search(r"[,;:—–\-’”'\"]\s*$", rtext)
                    and (not _SENT_END_RE.search(rtext) or has_domain)
                ):
                    continue
                if is_split_margin and len(rtext) <= 110 and gap_above >= 0.65 * body_lh:
                    continue
                if (
                    rmax_sz <= 0.88 * body_size
                    and len(rtext) <= 95
                    and gap_above >= 0.75 * body_lh
                    and (not _SENT_END_RE.search(rtext) or has_domain)
                ):
                    continue
                if (
                    len(rtext) <= 95
                    and gap_above >= 0.85 * body_lh
                    and re.search(
                        r"(?:free\s+ebooks|planet\s+ebook|all\s+rights\s+reserved)",
                        rtext,
                        re.I,
                    )
                ):
                    continue

        kept_rows.append(row_sorted)

    surviving = [ln for row in kept_rows for ln in row]
    if not surviving:
        return [], []

    # Reattach ornamental drop-caps to top-aligned opening line and align wrapped drop-cap lines
    consumed_ids: set[int] = set()
    for i, dc in enumerate(surviving):
        if i in consumed_ids or not _DROPCAP_RE.fullmatch(dc["text"]):
            continue
        if not (dc["max_size"] >= 1.42 * body_size or dc["lh"] >= 1.65 * body_lh):
            continue
        dc_w = max(1.0, dc["x1"] - dc["x0"])
        candidates: list[tuple[float, float, int]] = []
        for j, tgt in enumerate(surviving):
            if j == i or j in consumed_ids:
                continue
            if tgt["max_size"] >= 0.85 * dc["max_size"] and tgt["lh"] >= 0.85 * dc["lh"]:
                continue
            dx = tgt["x0"] - dc["x1"]
            if tgt["x0"] <= dc["x0"] + 0.5:
                continue
            if not (-0.65 * dc_w - 4.0 <= dx <= dc_w + 18.0):
                continue
            if not (dc["y0"] <= tgt["y1"] and dc["y1"] >= tgt["y0"] + 0.25 * tgt["lh"]):
                continue
            if abs(tgt["y0"] - dc["y0"]) > max(20.0, 1.15 * dc["lh"]):
                continue
            candidates.append((abs(tgt["y0"] - dc["y0"]), abs(dx), j))
        if not candidates:
            continue
        candidates.sort()
        _, _, best_j = candidates[0]
        tgt = surviving[best_j]
        wrap_x0 = tgt["x0"]
        dx = tgt["x0"] - dc["x1"]
        need_space = (
            dc["raw_trailing_space"]
            or tgt["text"][:1].isupper()
            or (dc["text"][-1] in {"I", "A"} and dx >= 0.45 * body_size)
        )
        tgt["text"] = f"{dc['text']} {tgt['text']}" if need_space else f"{dc['text']}{tgt['text']}"
        tgt["box_x0"] = min(dc["x0"], tgt["box_x0"])
        tgt["box_y0"] = min(dc["y0"], tgt["box_y0"])
        tgt["box_x1"] = max(dc["x1"], tgt["box_x1"])
        tgt["box_y1"] = max(dc["y1"], tgt["box_y1"])
        tgt["flow_x0"] = dc["x0"]
        consumed_ids.add(i)
        for k, other in enumerate(surviving):
            if k == best_j or k in consumed_ids:
                continue
            mid_y = 0.5 * (other["line_y0"] + other["line_y1"])
            if other["line_y0"] >= tgt["line_y0"] and mid_y < dc["y1"] - 1.5 and abs(other["x0"] - wrap_x0) <= 2.8:
                other["flow_x0"] = dc["x0"]

    active_lines = [ln for idx, ln in enumerate(surviving) if idx not in consumed_ids]
    ordered = _order_column_lines(active_lines, pw)

    # Coalesce horizontal segments sitting on the same baseline within the same column
    visual_lines: list[dict[str, Any]] = []
    for ln in ordered:
        if visual_lines:
            prev = visual_lines[-1]
            min_lh = max(1.0, min(prev["lh"], ln["lh"]))
            h_gap = ln["box_x0"] - prev["box_x1"]
            if (
                prev["col_id"] == ln["col_id"]
                and abs(ln["line_y0"] - prev["line_y0"]) <= 0.38 * min_lh
                and abs(ln["line_y1"] - prev["line_y1"]) <= 0.45 * min_lh
                and h_gap >= -3.0
            ):
                sep = "" if (h_gap < 0.8 and prev["text"].endswith("-")) else " "
                prev["text"] = f"{prev['text']}{sep}{ln['text']}".strip()
                prev["box_x0"] = min(prev["box_x0"], ln["box_x0"])
                prev["box_y0"] = min(prev["box_y0"], ln["box_y0"])
                prev["box_x1"] = max(prev["box_x1"], ln["box_x1"])
                prev["box_y1"] = max(prev["box_y1"], ln["box_y1"])
                prev["line_y0"] = min(prev["line_y0"], ln["line_y0"])
                prev["line_y1"] = max(prev["line_y1"], ln["line_y1"])
                prev["max_size"] = max(prev["max_size"], ln["max_size"])
                prev["is_mono"] = prev["is_mono"] and ln["is_mono"]
                continue
        visual_lines.append(dict(ln))

    if not visual_lines:
        return [], []

    col_groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for vl in visual_lines:
        col_groups.setdefault(vl["col_id"], []).append(vl)

    col_stats: dict[tuple[int, int], tuple[float, float, float]] = {}
    for cid, grp in col_groups.items():
        prose_grp = [g for g in grp if abs(g["size"] - body_size) <= 1.8 and not g["is_mono"]] or grp
        xs = sorted(g["flow_x0"] for g in prose_grp)
        x1s = sorted(g["box_x1"] for g in prose_grp)
        col_left = xs[max(0, len(xs) // 10)]
        near_min = [x for x in xs if x <= xs[0] + 3.0]
        if len(near_min) >= 2:
            col_left = sum(near_min) / len(near_min)
        col_right = x1s[min(len(x1s) - 1, int(len(x1s) * 0.85))]
        dys = sorted(
            grp[k + 1]["line_y0"] - grp[k]["line_y0"]
            for k in range(len(grp) - 1)
            if 0.55 * body_lh <= (grp[k + 1]["line_y0"] - grp[k]["line_y0"]) <= 2.4 * body_lh
            and abs(grp[k]["size"] - body_size) <= 1.8
            and abs(grp[k + 1]["size"] - body_size) <= 1.8
        )
        if len(dys) >= 3:
            base_dy = dys[len(dys) // 4]
        elif dys:
            base_dy = min(dys[0], 1.85 * body_lh)
        else:
            base_dy = 1.35 * body_lh
        col_stats[cid] = (col_left, max(col_left + 20.0, col_right), base_dy)

    indent_thresh = max(6.0, 0.65 * body_size)
    paragraphs: list[dict[str, Any]] = []
    for vl in visual_lines:
        if not paragraphs:
            p0 = dict(vl)
            p0["n_lines"] = 1
            p0["lines"] = [vl]
            p0["last_x0"] = vl["flow_x0"]
            p0["last_x1"] = vl["box_x1"]
            p0["last_y0"] = vl["line_y0"]
            p0["last_y1"] = vl["line_y1"]
            p0["last_lh"] = vl["lh"]
            p0["last_text"] = vl["text"]
            paragraphs.append(p0)
            continue

        prev = paragraphs[-1]
        col_left, col_right, base_dy = col_stats[vl["col_id"]]
        col_w = max(20.0, col_right - col_left)
        dy = vl["line_y0"] - prev["last_y0"]
        v_gap = vl["line_y0"] - prev["last_y1"]
        min_sz = max(1.0, min(prev["size"], vl["size"]))
        max_sz = max(prev["size"], vl["size"])

        same_col = vl["col_id"] == prev["col_id"]
        same_scale = (
            max_sz <= 1.18 * min_sz
            and prev["max_size"] < 1.25 * body_size
            and vl["max_size"] < 1.25 * body_size
        )
        same_mono = prev["is_mono"] == vl["is_mono"]
        max_dy = (1.42 * base_dy) if (prev["is_mono"] and vl["is_mono"]) else max(1.22 * base_dy, prev["last_lh"] + 2.2)
        close_vert = -0.40 * min(prev["last_lh"], vl["lh"]) <= v_gap and dy <= max_dy

        prev_ends_sent = bool(_SENT_END_RE.search(prev["last_text"]))
        prev_ends_hyphen = prev["last_text"].endswith(("-", "\u00ad")) and not prev["last_text"].endswith(" -")
        prev_reaches_right = prev["last_x1"] >= col_right - 0.10 * col_w
        prev_short_right = prev["last_x1"] < col_right - 0.14 * col_w

        dx_from_prev = vl["flow_x0"] - prev["last_x0"]
        curr_indented_from_col = (vl["flow_x0"] - col_left) >= indent_thresh

        hanging_wrap = (
            dx_from_prev >= indent_thresh
            and prev_reaches_right
            and not prev_ends_sent
            and (prev_ends_hyphen or vl["text"][:1].islower())
        )
        prev_mid = 0.5 * (prev["last_x0"] + prev["last_x1"])
        curr_mid = 0.5 * (vl["box_x0"] + vl["box_x1"])
        col_mid = 0.5 * (col_left + col_right)
        both_centered = (
            prev["last_x0"] >= col_left + 0.06 * col_w
            and vl["box_x0"] >= col_left + 0.06 * col_w
            and prev["last_x1"] <= col_right - 0.06 * col_w
            and vl["box_x1"] <= col_right - 0.06 * col_w
            and abs(prev_mid - col_mid) <= 0.08 * col_w
            and abs(curr_mid - col_mid) <= 0.08 * col_w
            and abs(prev_mid - curr_mid) <= 0.06 * col_w
        )
        indented_new = False
        if not prev["is_mono"] and not vl["is_mono"] and not both_centered:
            if dx_from_prev >= indent_thresh and not hanging_wrap:
                indented_new = True
            elif (
                curr_indented_from_col
                and (vl["flow_x0"] - col_left) <= 2.4 * body_size
                and prev["n_lines"] == 1
                and prev_ends_sent
                and (prev_short_right or vl["text"][:1] in "‘“\"'")
            ):
                indented_new = True
            elif prev_short_right and prev_ends_sent and curr_indented_from_col:
                indented_new = True
            elif abs(dx_from_prev) > 0.08 * pw and not (
                prev["n_lines"] == 1
                and (prev["last_x0"] - col_left) >= indent_thresh
                and abs(vl["flow_x0"] - col_left) < indent_thresh
            ):
                indented_new = True

        bullet_new = not vl["is_mono"] and (
            bool(_BULLET_GLYPH_RE.match(vl["text"]))
            or (
                bool(_LIST_ITEM_RE.match(vl["text"]))
                and (prev_short_right or prev_ends_sent or prev["last_text"].endswith(":"))
            )
        )

        if same_col and same_scale and same_mono and close_vert and not indented_new and not bullet_new:
            prev["text"] = _join_wrapped_lines(prev["text"], vl["text"], is_mono=prev["is_mono"])
            prev["box_x0"] = min(prev["box_x0"], vl["box_x0"])
            prev["box_y0"] = min(prev["box_y0"], vl["box_y0"])
            prev["box_x1"] = max(prev["box_x1"], vl["box_x1"])
            prev["box_y1"] = max(prev["box_y1"], vl["box_y1"])
            prev["n_lines"] += 1
            prev["lines"].append(vl)
            prev["last_x0"] = vl["flow_x0"]
            prev["last_x1"] = vl["box_x1"]
            prev["last_y0"] = vl["line_y0"]
            prev["last_y1"] = vl["line_y1"]
            prev["last_lh"] = vl["lh"]
            prev["last_text"] = vl["text"]
        else:
            p_new = dict(vl)
            p_new["n_lines"] = 1
            p_new["lines"] = [vl]
            p_new["last_x0"] = vl["flow_x0"]
            p_new["last_x1"] = vl["box_x1"]
            p_new["last_y0"] = vl["line_y0"]
            p_new["last_y1"] = vl["line_y1"]
            p_new["last_lh"] = vl["lh"]
            p_new["last_text"] = vl["text"]
            paragraphs.append(p_new)

    body_blocks: list[dict[str, Any]] = []
    clean_paragraphs: list[str] = []
    for m in paragraphs:
        is_heading = m["max_size"] >= 1.22 * body_size and m["n_lines"] <= 3
        if not m["is_mono"] and not is_heading and len(m["lines"]) >= 2:
            if _is_verse_block(m["lines"], col_stats[m["col_id"]], indent_thresh):
                m["text"] = "\n".join(ln["text"] for ln in m["lines"])
        txt = m["text"].replace("\u00ad", "").strip()
        if not txt or re.fullmatch(r"[\d\s]+", txt):
            continue
        if len(txt) >= 3 or any(c.isalpha() for c in txt):
            clean_paragraphs.append(txt)
        if len(txt) < 8:
            continue
        if is_heading or (len(txt) < 80 and not _SENT_END_RE.search(txt)):
            continue
        body_blocks.append(
            {
                "idx": len(body_blocks),
                "text": txt,
                "x": round(max(0.0, min(100.0, m["box_x0"] / pw * 100.0)), 2),
                "y": round(max(0.0, min(100.0, m["box_y0"] / ph * 100.0)), 2),
                "w": round(max(1.0, min(100.0, (m["box_x1"] - m["box_x0"]) / pw * 100.0)), 2),
                "h": round(max(0.8, min(100.0, (m["box_y1"] - m["box_y0"]) / ph * 100.0)), 2),
            }
        )
    return body_blocks, clean_paragraphs


def _extract_page_from_reflow_md(md: str, page: int) -> str:
    """Extract clean paragraphs for a specific 1-based page from cached `### Page N` reflow markdown."""
    if not md:
        return ""
    chunks = re.split(r"(?m)^###\s+Page\s+(\d+)\s*$", md)
    if len(chunks) < 3:
        return ""
    for i in range(1, len(chunks) - 1, 2):
        if int(chunks[i]) == page:
            raw_body = chunks[i + 1].strip()
            paras = [p.strip() for p in re.split(r"\n{2,}", raw_body) if p.strip()]
            cleaned: list[str] = []
            for p_idx, p in enumerate(paras):
                one_line = _normalize_latin_ligatures(" ".join(p.split()))
                alpha = sum(1 for c in one_line if c.isalpha())
                if p_idx == 0 and len(one_line) <= 96 and alpha >= 3 and one_line.isupper():
                    continue
                if p_idx == len(paras) - 1 and re.fullmatch(r"(?:page\s*)?[\divxlcdm]+", one_line, re.I):
                    continue
                cleaned.append(one_line)
            return "\n\n".join(cleaned)
    return ""


def cached_ocr_blocks(chapter, page):
    """Reflow anchors only. Never assign page coordinates to OCR without geometry."""
    text = _extract_page_from_reflow_md(chapter.get("reflow_md") or "", page)
    if not text or text.startswith("_Scanned page"):
        return []
    return [{"idx": i, "text": _normalize_latin_ligatures(_STRIP_GLYPHS_RE.sub("", part)).strip(), "ocr": True}
            for i, part in enumerate(text.split("\n\n"))]


class LibraryStore:
    """SQLite-backed local PDF library with real cover/page rendering and Obsidian/Neovim Markdown memory."""

    def __init__(self, data_dir: Path | None = None, memory_dir: Path | None = None):
        self.data_dir = (data_dir or Path(os.environ.get("FOLIO_DATA_DIR", Path.home() / ".folio"))).expanduser().resolve()
        self.covers_dir = self.data_dir / "covers"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        self.memory_dir = (memory_dir or Path(os.environ.get("FOLIO_MEMORY_DIR", Path.home() / "ReadingMemory"))).expanduser().resolve()
        self.db_path = self.data_dir / "library.db"
        self._crux_cache: dict[tuple[str, int], tuple[list[float], int | None]] = {}
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self) -> None:
        with self._conn() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    path TEXT UNIQUE NOT NULL,
                    filename TEXT NOT NULL,
                    sha256_head TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT DEFAULT '',
                    pages INTEGER NOT NULL,
                    size_mb REAL NOT NULL,
                    avg_chars INTEGER NOT NULL,
                    needs_ocr INTEGER DEFAULT 0,
                    ocr_done INTEGER DEFAULT 0,
                    is_book INTEGER DEFAULT 1,
                    is_book_prob REAL DEFAULT 0.9,
                    user_override TEXT DEFAULT NULL,
                    shelf TEXT DEFAULT 'fiction_narrative',
                    cognitive_load REAL DEFAULT 1.5,
                    duplicate_of TEXT DEFAULT NULL,
                    front_digest TEXT DEFAULT '',
                    toc_json TEXT DEFAULT '[]',
                    source_root TEXT DEFAULT '',
                    last_opened_at TEXT DEFAULT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chapters (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    start_page INTEGER NOT NULL,
                    end_page INTEGER NOT NULL,
                    est_min INTEGER NOT NULL,
                    source TEXT DEFAULT 'toc',
                    snippet TEXT DEFAULT '',
                    reflow_md TEXT DEFAULT '',
                    last_read_page INTEGER DEFAULT 0,
                    completed_at TEXT DEFAULT NULL,
                    next_review_at TEXT DEFAULT NULL,
                    review_interval_days INTEGER DEFAULT 0,
                    last_recall_score REAL DEFAULT NULL,
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS transfer_challenges (
                    chapter_id TEXT PRIMARY KEY,
                    recall_id INTEGER NOT NULL,
                    token TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    target TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS verified_transfers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recall_id INTEGER NOT NULL,
                    book_id TEXT NOT NULL,
                    chapter_id TEXT NOT NULL,
                    chapter_title TEXT NOT NULL,
                    start_page INTEGER NOT NULL,
                    end_page INTEGER NOT NULL,
                    source_page INTEGER,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    explanation TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recalls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_id TEXT NOT NULL,
                    chapter_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    transcript TEXT NOT NULL,
                    input_mode TEXT NOT NULL,
                    depth_score REAL NOT NULL,
                    has_misconception INTEGER NOT NULL,
                    nailed_json TEXT NOT NULL,
                    missed_json TEXT NOT NULL,
                    takeaway TEXT DEFAULT '',
                    next_review_at TEXT NOT NULL,
                    md_path TEXT DEFAULT '',
                    echo_json TEXT DEFAULT ''
                );
                """
            )
            if not any(row["name"] == "active" for row in con.execute("PRAGMA table_info(books)")):
                con.execute("ALTER TABLE books ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            self.has_search = chapter_search.initialize(con)
            chapter_cols = {row["name"] for row in con.execute("PRAGMA table_info(chapters)")}
            if "opened_at" not in chapter_cols:
                con.execute("ALTER TABLE chapters ADD COLUMN opened_at TEXT")
            con.execute("""CREATE TABLE IF NOT EXISTS bookmarks (
                book_id TEXT PRIMARY KEY, chapter_id TEXT NOT NULL, page INTEGER NOT NULL,
                block_idx INTEGER NOT NULL, passage TEXT NOT NULL
            )""")
            recall_cols = {row["name"] for row in con.execute("PRAGMA table_info(recalls)").fetchall()}
            if "echo_json" not in recall_cols:
                con.execute("ALTER TABLE recalls ADD COLUMN echo_json TEXT DEFAULT ''")
            if "start_page" not in recall_cols:
                con.execute("ALTER TABLE recalls ADD COLUMN start_page INTEGER")
            if "end_page" not in recall_cols:
                con.execute("ALTER TABLE recalls ADD COLUMN end_page INTEGER")

    def page_counts(self, book_id):
        with self._conn() as con:
            return chapter_search.word_counts(con, book_id)

    def count_books(self) -> int:
        with self._conn() as con:
            return int(con.execute("SELECT COUNT(*) FROM books").fetchone()[0])

    def _probe_epub(self, path: Path, source_root: str) -> dict[str, Any]:
        """Validate & convert an EPUB2/3 into a stable PDF proxy in data_dir without touching the source folder."""
        st = path.stat()
        size_mb = round(st.st_size / (1024 * 1024), 2)
        bid = _short_id(path)
        proxy_res = epub_reader.ensure_epub_pdf_proxy(
            path,
            data_dir=self.data_dir,
            book_id=bid,
            covers_dir=self.covers_dir,
        )
        proxy_path_str = str(proxy_res.proxy_pdf_path)
        if not proxy_res.reused_cached:
            for key in [k for k in _PAGE_CACHE if k[0] == proxy_path_str]:
                _PAGE_CACHE.pop(key, None)

        with fitz.open(proxy_res.proxy_pdf_path) as doc:
            signals = tr.extract_pdf_signals(doc, path)

        opf_title = (proxy_res.metadata.title or "").strip()
        if tr.is_meaningful_meta_title(opf_title) and not epub_reader.is_epub_filename(opf_title):
            signals["title"] = tr._smart_title_case(opf_title)[:100]
            signals["meta_title"] = opf_title[:120]
        opf_author = (proxy_res.metadata.author or "").strip()
        if tr.is_meaningful_author(opf_author):
            signals["author"] = opf_author[:80]
            signals["meta_author"] = opf_author[:80]
        if proxy_res.metadata.isbn and proxy_res.metadata.isbn not in (signals.get("front_raw") or ""):
            signals["front_raw"] = f"ISBN {proxy_res.metadata.isbn}\n{signals.get('front_raw') or ''}"[:2600]

        return {
            "id": bid,
            "path": proxy_path_str,
            "filename": path.name,
            "sha256_head": _sha256_head(path),
            "size_mb": size_mb,
            "source_root": source_root,
            **signals,
        }

    def _existing_active_fingerprints(self, con: sqlite3.Connection, exclude_ids: set[str] | None = None) -> dict[str, str]:
        """Map full SHA-256 of non-demo active canonical books to book_id for mixed folder/upload dedup."""
        demo_root = (Path(__file__).resolve().parent / "demo_library").resolve()
        skip = exclude_ids or set()
        rows = con.execute(
            "SELECT id, path, filename, source_root FROM books WHERE active = 1 AND duplicate_of IS NULL"
        ).fetchall()
        fp_to_id: dict[str, str] = {}
        for r in rows:
            bid = str(r["id"])
            if bid in skip:
                continue
            src_root = str(r["source_root"] or "")
            if src_root:
                try:
                    if Path(src_root).resolve() == demo_root:
                        continue
                except OSError:
                    pass
            if epub_reader.is_epub_filename(r["filename"]):
                sidecar = self.data_dir / "epub_proxies" / f"{bid}.json"
                if sidecar.is_file():
                    try:
                        sha = str(json.loads(sidecar.read_text(encoding="utf-8")).get("sha256") or "")
                        if sha:
                            fp_to_id.setdefault(sha, bid)
                            continue
                    except Exception:
                        pass
            p = Path(str(r["path"]))
            if p.is_file():
                try:
                    fp_to_id.setdefault(tr.compute_exact_fingerprint(p), bid)
                except OSError:
                    pass
        return fp_to_id

    @staticmethod
    def _render_pdf_cover(doc: fitz.Document, cover_path: Path) -> None:
        pix = doc[0].get_pixmap(dpi=95, alpha=False)
        im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        if im.width > 360:
            im = im.resize((360, int(im.height * 360 / im.width)), Image.Resampling.LANCZOS)
        im.save(cover_path, format="JPEG", quality=84, optimize=True)

    def _probe_pdf(self, path: Path, source_root: str) -> dict[str, Any] | None:
        if epub_reader.is_epub_filename(path):
            try:
                return self._probe_epub(path, source_root)
            except Exception:
                return None
        try:
            st = path.stat()
            size_mb = round(st.st_size / (1024 * 1024), 2)
            with fitz.open(path) as doc:
                if doc.is_encrypted:
                    return None
                pages = len(doc)
                if pages < 4:
                    return None
                # Render crisp page-1 cover thumbnail immediately, or redraw when the PDF is newer than the saved cover
                bid = _short_id(path)
                resolved_str = str(path.resolve())
                cover_path = self.covers_dir / f"{bid}.jpg"
                if (not cover_path.is_file()) or (st.st_mtime_ns > cover_path.stat().st_mtime_ns):
                    self._render_pdf_cover(doc, cover_path)
                    for key in [k for k in _PAGE_CACHE if k[0] == resolved_str]:
                        _PAGE_CACHE.pop(key, None)
                signals = tr.extract_pdf_signals(doc, path)
                return {
                    "id": bid,
                    "path": resolved_str,
                    "filename": path.name,
                    "sha256_head": _sha256_head(path),
                    "size_mb": size_mb,
                    "source_root": source_root,
                    **signals,
                }
        except Exception:
            return None

    def _clean_snippet(self, raw_page_text: str, chapter_title: str) -> str:
        """Extract clean opening body prose, skipping running headers and repeated chapter title."""
        raw_page_text = _normalize_latin_ligatures(raw_page_text)
        lines = [ln.strip() for ln in raw_page_text.splitlines() if ln.strip()]
        ct_norm = re.sub(r"[^a-z0-9]+", " ", chapter_title.lower()).strip()
        kept: list[str] = []
        for idx, ln in enumerate(lines):
            # Drop short top running headers (mostly ALL CAPS) and page numbers
            if idx < 3 and (ln.isdigit() or (len(ln) <= 90 and ln.upper() == ln and sum(c.isalpha() for c in ln) >= 4)):
                continue
            ln_norm = re.sub(r"[^a-z0-9]+", " ", ln.lower()).strip()
            if idx < 4 and ct_norm and (ln_norm == ct_norm or (len(ct_norm) >= 8 and ln_norm.startswith(ct_norm))):
                continue
            kept.append(ln)
        joined = " ".join(kept or lines)
        joined = re.sub(r"\s+", " ", joined).strip()
        if len(joined) <= 560:
            return joined
        cut = joined[:560].rsplit(" ", 1)[0].rstrip(" ,;:-")
        return cut + "…"

    def _estimate_reading_minutes(self, doc: fitz.Document, start_p: int, end_p: int) -> int:
        """Estimate reading time from actual word density (220 wpm) with sensible page fallback for scans."""
        span = max(1, end_p - start_p + 1)
        sample_end = min(end_p, start_p + 11, len(doc))
        words = 0
        sampled = max(1, sample_end - start_p + 1)
        for p in range(start_p, sample_end + 1):
            words += len(doc[p - 1].get_text("text").split())
        if words >= sampled * 25:
            est_total_words = int((words / sampled) * span)
            return max(2, min(45, round(est_total_words / 220.0)))
        return max(3, min(45, int(span * 1.5)))

    def _detect_toc_pages(self, doc: fitz.Document) -> set[int]:
        """Identify front-matter Contents pages so heading anchor search never traps on the TOC page itself."""
        toc_pages: set[int] = set()
        for p in range(1, min(14, len(doc)) + 1):
            txt = doc[p - 1].get_text("text")
            low = txt.lower()
            dotted = len(re.findall(r"\.{3,}\s*p?\.?\s*\d+", low))
            lines_with_p = len(re.findall(r"\bp\.\s*\d+\b", low))
            if "contents" in low[:260] or dotted >= 2 or lines_with_p >= 3:
                toc_pages.add(p)
        return toc_pages

    def _build_chapters_for_doc(
        self,
        book_id: str,
        path: Path,
        toc_raw: list[Any],
        extracted_chapters: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Extract finishable chapters from embedded TOC, 105B TOC + heading anchor, or deterministic 15-page chunks."""
        with fitz.open(path) as doc:
            n_pages = len(doc)
            chapters: list[dict[str, Any]] = []

            # 1. Embedded PDF TOC
            if toc_raw:
                levels = {}
                for level, title, page in toc_raw:
                    title = " ".join(str(title).split())
                    if 1 <= page <= n_pages and title and not SKIP_TOC_RE.match(title):
                        levels.setdefault(level, []).append((title[:96], int(page)))
                # Some publishers put the book or volume at level 1 and chapters beneath it.
                entries = levels.get(1, [])
                if len(entries) < 2 or all(re.match(r"^(volume|part|book)\s+[ivxlcdm0-9]+\b", t, re.I) for t, _ in entries):
                    entries = next((levels[l] for l in sorted(levels) if l > 1 and len(levels[l]) >= 2), entries)
                # Multiple destinations on the same printed page form one reading unit.
                filtered = [(t, p) for p, t in sorted({p: t for t, p in reversed(entries)}.items())]
                titles = [t for t, _ in filtered]
                if len(set(titles)) < len(titles):
                    repeated = {t for t in set(titles) if titles.count(t) > 1}
                    filtered = [(f"{t} · p. {p}" if t in repeated else t, p) for t, p in filtered]
                for i, (ct, sp) in enumerate(filtered):
                    ep = filtered[i + 1][1] - 1 if i + 1 < len(filtered) else n_pages
                    ep = max(sp, min(n_pages, ep))
                    span = ep - sp + 1
                    # Split overly long chapters (>45p) into finishable halves
                    if span > 45:
                        mid = sp + span // 2
                        for sub_i, (a, b) in enumerate([(sp, mid - 1), (mid, ep)], start=1):
                            snip = self._clean_snippet(doc[a - 1].get_text("text"), ct)
                            chapters.append(
                                {
                                    "title": f"{ct} (Part {sub_i})",
                                    "start_page": a,
                                    "end_page": b,
                                    "est_min": self._estimate_reading_minutes(doc, a, b),
                                    "source": "toc",
                                    "snippet": snip,
                                }
                            )
                    elif span >= 1:
                        snip = self._clean_snippet(doc[sp - 1].get_text("text"), ct)
                        chapters.append(
                            {
                                "title": ct,
                                "start_page": sp,
                                "end_page": ep,
                                "est_min": self._estimate_reading_minutes(doc, sp, ep),
                                "source": "toc",
                                "snippet": snip,
                            }
                        )

            # 2. 105B-extracted TOC verified via heading search (skips Contents pages & enforces monotonic start pages!)
            if not chapters and extracted_chapters:
                toc_pages = self._detect_toc_pages(doc)
                min_body_page = (max(toc_pages) + 1) if toc_pages else 2
                anchored: list[tuple[str, int]] = []
                prev_found = min_body_page - 1
                for ch in extracted_chapters[:24]:
                    ct = " ".join(str(ch.get("title") or "").split())[:96]
                    pp = int(ch.get("printed_page") or 0)
                    if not ct or pp <= 0:
                        continue
                    stripped = re.sub(r"^(chapter\s+\d+\s*[:.\-–]?\s*|book\s+[ivx]+\s*[:.\-–·]?\s*|\d+[.\s]+)", "", ct, flags=re.I).strip()
                    needle = re.sub(r"\s+", " ", stripped or ct).lower()[:20]
                    found = None
                    lo = max(min_body_page, prev_found + 1, pp - 4)
                    hi = min(n_pages, max(lo, pp + 30))
                    for cand in range(lo, hi + 1):
                        if cand in toc_pages:
                            continue
                        ptxt = re.sub(r"\s+", " ", doc[cand - 1].get_text("text")).lower()
                        if needle and needle in ptxt:
                            found = cand
                            break
                    if found is None and min_body_page <= pp <= n_pages and pp > prev_found:
                        found = pp
                    if found is not None:
                        anchored.append((ct, found))
                        prev_found = found
                anchored.sort(key=lambda x: x[1])
                for i, (ct, sp) in enumerate(anchored):
                    ep = anchored[i + 1][1] - 1 if i + 1 < len(anchored) else n_pages
                    ep = max(sp, min(n_pages, ep))
                    snip = self._clean_snippet(doc[sp - 1].get_text("text"), ct)
                    chapters.append(
                        {
                            "title": ct,
                            "start_page": sp,
                            "end_page": ep,
                            "est_min": self._estimate_reading_minutes(doc, sp, ep),
                            "source": "105b",
                            "snippet": snip,
                        }
                    )

            # 3. Deterministic reading-chunk fallback (skips cover + TOC pages!)
            if not chapters:
                toc_pages = self._detect_toc_pages(doc)
                start = (max(toc_pages) + 1) if toc_pages else (2 if n_pages > 4 else 1)
                start = min(start, n_pages)
                chunk_size = 12 if n_pages > 36 else max(2, (n_pages - start + 1) // 2)
                part_no = 1
                p = start
                while p <= n_pages:
                    ep = min(n_pages, p + chunk_size - 1)
                    raw_lines = [ln.strip() for ln in doc[p - 1].get_text("text").splitlines() if len(ln.strip()) >= 5]
                    heading = raw_lines[0][:68] if raw_lines else f"Section {part_no} (pp. {p}–{ep})"
                    snip = self._clean_snippet(doc[p - 1].get_text("text"), heading)
                    chapters.append(
                        {
                            "title": heading,
                            "start_page": p,
                            "end_page": ep,
                            "est_min": self._estimate_reading_minutes(doc, p, ep),
                            "source": "chunk",
                            "snippet": snip,
                        }
                    )
                    p = ep + 1
                    part_no += 1

        out = []
        for idx, ch in enumerate(chapters):
            out.append({"id": f"{book_id}_c{idx + 1:02d}", "book_id": book_id, "idx": idx + 1, **ch})
        return out

    async def scan_folders(
        self,
        folders: list[Path],
        *,
        sarvam: sv.SarvamClient | None = None,
        min_pages: int = 12,
        max_files: int = 60,
        clear_existing: bool = False,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Non-destructively probe PDFs across folders, batch-triage via Sarvam Prism, and index chapters."""
        t0 = time.perf_counter()

        async def emit(msg: str) -> None:
            if on_progress:
                await on_progress(msg)

        # 1. Discover PDFs & EPUBs (read-only; never descend into store.data_dir)
        await emit("Discovering books across selected folders…")
        candidates: list[tuple[int, float, Path, str]] = []
        data_root = self.data_dir.resolve()
        for folder in folders:
            root = folder.expanduser().resolve()
            if not root.exists() or root == data_root:
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                cur_dir = Path(dirpath).resolve()
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in SKIP_DIRS
                    and not d.startswith(".")
                    and (cur_dir / d).resolve() != data_root
                ]
                for fn in filenames:
                    low_fn = fn.lower()
                    if not low_fn.endswith((".pdf", ".epub")) or fn.startswith("."):
                        continue
                    fp = Path(dirpath) / fn
                    try:
                        st = fp.stat()
                        min_bytes = 512 if low_fn.endswith(".epub") else 2_000
                        if st.st_size < min_bytes:
                            continue
                        candidates.append((st.st_size, st.st_mtime, fp, str(root)))
                    except OSError:
                        continue

        # Prioritize typical digital books & recent additions before oversized raw scans
        def _cand_priority(item: tuple[int, float, Path, str]) -> tuple[int, float, int]:
            sz, mtime, fp_item, _ = item
            lo_bytes = 5_000 if epub_reader.is_epub_filename(fp_item) else 150_000
            sweet_spot = 1 if (lo_bytes <= sz <= 85_000_000) else 0
            return (sweet_spot, mtime, sz)

        probed: list[dict[str, Any]] = []
        epub_floor = epub_reader.epub_min_pages(min_pages)
        for _, _, fp, root_s in sorted(candidates, key=_cand_priority, reverse=True):
            if len(probed) >= max_files:
                break
            pr = self._probe_pdf(fp, root_s)
            if not pr:
                continue
            req_pages = epub_floor if epub_reader.is_epub_filename(pr["filename"]) else min_pages
            if pr["pages"] < req_pages and len(candidates) > 15:
                continue
            probed.append(pr)

        await emit(f"Probed {len(probed)} books locally in {time.perf_counter() - t0:.2f}s (zero files moved).")

        # 2. Exact & near-duplicate detection with canonical selection (prefers active progress, digital copy, clean filename, TOC)
        with self._conn() as con:
            pref_rows = con.execute(
                """
                SELECT DISTINCT b.id FROM books b
                LEFT JOIN chapters c ON c.book_id = b.id
                WHERE b.user_override IS NOT NULL OR b.ocr_done = 1 OR b.last_opened_at IS NOT NULL
                   OR c.last_read_page > 0 OR c.completed_at IS NOT NULL
                """
            ).fetchall()
            preferred_ids = {str(r["id"]) for r in pref_rows}
            existing_fps = (
                {}
                if clear_existing
                else self._existing_active_fingerprints(con, exclude_ids={pr["id"] for pr in probed})
            )
        tr.assign_duplicates(probed, preferred_ids=preferred_ids)
        if existing_fps:
            for pr in probed:
                if not pr.get("duplicate_of"):
                    ex_id = existing_fps.get(pr.get("exact_fingerprint") or "")
                    if ex_id:
                        pr["duplicate_of"] = ex_id
                        pr["duplicate_reason"] = "exact_bytes"

        # 3. Batched Sarvam Prism triage (10 PDFs x 3 decisions per call, 0 output tokens!)
        prism_ms = 0
        mode = "live" if sarvam else "offline"
        non_dupes = [pr for pr in probed if not pr["duplicate_of"]]
        if sarvam and non_dupes:
            await emit(f"Classifying {len(non_dupes)} PDFs via Sarvam Prism (batched, 0 output tokens)…")
            async with httpx.AsyncClient(timeout=90.0) as http:
                for i in range(0, len(non_dupes), 10):
                    batch = non_dupes[i : i + 10]
                    try:
                        res = await sarvam.triage_batch(http, batch)
                        prism_ms += res["elapsed_ms"]
                        for pr, tri in zip(batch, res["items"]):
                            pr.update(tri)
                    except Exception:
                        for pr in batch:
                            pr.update(_offline_triage(pr))
                            mode = "offline"

                # Preserve ambiguous portrait zero-text scanned PDFs for Document AI OCR
                for pr in non_dupes:
                    if pr["needs_ocr"] and not pr.get("is_book"):
                        off_scan = _offline_triage(pr)
                        if off_scan["is_book"]:
                            pr["is_book"] = True
                            pr["is_book_prob"] = max(float(pr.get("is_book_prob") or 0.0), off_scan["is_book_prob"])
                            if pr.get("shelf") in ("nonbook_noise", "academic_paper"):
                                pr["shelf"] = off_scan["shelf"]

                # Recover titles/chapters via Sarvam 105B for up to 8 digital books missing embedded TOC
                no_toc_books = [pr for pr in non_dupes if pr.get("is_book") and not pr["toc_raw"] and not pr["needs_ocr"]][:8]
                if no_toc_books:
                    await emit(f"Extracting chapters via Sarvam 105B for {len(no_toc_books)} book(s) without embedded TOC…")
                    for pr in no_toc_books:
                        try:
                            toc_res = await sarvam.extract_toc(http, pr["front_digest"])
                            if not _is_meaningful_meta_title(pr["meta_title"]) and _is_meaningful_meta_title(toc_res.get("title") or ""):
                                pr["title"] = toc_res["title"].strip()[:100]
                            if toc_res.get("author") and tr.is_meaningful_author(str(toc_res["author"])):
                                pr["author"] = str(toc_res["author"]).strip()[:80]
                            pr["extracted_chapters"] = toc_res.get("chapters") or []
                        except Exception:
                            pr["extracted_chapters"] = []
        else:
            for pr in non_dupes:
                pr.update(_offline_triage(pr))

        # Copy classification to duplicate entries so they show cleanly in Duplicates
        by_id = {pr["id"]: pr for pr in non_dupes}
        missing_orig_ids = {
            pr["duplicate_of"] for pr in probed if pr["duplicate_of"] and pr["duplicate_of"] not in by_id
        }
        if missing_orig_ids:
            with self._conn() as con:
                placeholders = ",".join("?" for _ in missing_orig_ids)
                for row in con.execute(
                    f"SELECT id, is_book, is_book_prob, shelf, cognitive_load FROM books WHERE id IN ({placeholders})",
                    tuple(missing_orig_ids),
                ):
                    by_id[str(row["id"])] = {
                        "is_book": bool(row["is_book"]),
                        "is_book_prob": float(row["is_book_prob"]),
                        "shelf": str(row["shelf"]),
                        "cognitive_load": float(row["cognitive_load"]),
                    }
        for pr in probed:
            if pr["duplicate_of"] and pr["duplicate_of"] in by_id:
                orig = by_id[pr["duplicate_of"]]
                pr["is_book"] = orig["is_book"]
                pr["is_book_prob"] = orig["is_book_prob"]
                pr["shelf"] = orig["shelf"]
                pr["cognitive_load"] = orig["cognitive_load"]
            elif pr["duplicate_of"]:
                pr.update(_offline_triage(pr))

        # 4. Persist books & chapters in SQLite
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        demo_root = (Path(__file__).resolve().parent / "demo_library").resolve()
        scanned_roots = {f.expanduser().resolve() for f in folders if f.expanduser().exists()}
        scanning_demo = any(r == demo_root or r.name == "demo_library" for r in scanned_roots)
        with self._conn() as con:
            # Switching folders archives the old shelf in the same transaction.
            # A cancelled scan must leave the existing library intact.
            if clear_existing:
                con.execute("UPDATE books SET active = 0")
            else:
                for ar in con.execute("SELECT id, path, filename, source_root FROM books WHERE active = 1").fetchall():
                    ar_root = None
                    if ar["source_root"]:
                        try:
                            ar_root = Path(ar["source_root"]).resolve()
                        except OSError:
                            ar_root = None
                    is_sample_row = bool(ar_root and (ar_root == demo_root or ar_root.name == "demo_library"))
                    in_scanned = bool(ar_root and ar_root in scanned_roots)
                    if (scanning_demo and is_sample_row) or in_scanned:
                        p_disk = Path(str(ar["path"]))
                        orig_epub_gone = (
                            epub_reader.is_epub_filename(ar["filename"])
                            and ar_root is not None
                            and not (ar_root / ar["filename"]).is_file()
                        )
                        if (not p_disk.is_file()) or orig_epub_gone:
                            con.execute("UPDATE books SET active = 0 WHERE id = ?", (ar["id"],))
            for pr in probed:
                existing = con.execute("SELECT user_override, ocr_done, front_digest, title FROM books WHERE id = ?", (pr["id"],)).fetchone()
                user_override = existing["user_override"] if existing else None
                ocr_done = int(existing["ocr_done"]) if existing else 0
                front_digest = existing["front_digest"] if (existing and ocr_done and existing["front_digest"]) else pr["front_digest"]
                title = existing["title"] if (existing and ocr_done and existing["title"]) else pr["title"]
                con.execute(
                    """
                    INSERT INTO books (
                        id, path, filename, sha256_head, title, author, pages, size_mb, avg_chars,
                        needs_ocr, ocr_done, is_book, is_book_prob, user_override, shelf, cognitive_load,
                        duplicate_of, front_digest, toc_json, source_root, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        active=1, title=excluded.title, author=excluded.author, pages=excluded.pages,
                        size_mb=excluded.size_mb, avg_chars=excluded.avg_chars, needs_ocr=excluded.needs_ocr,
                        is_book=excluded.is_book, is_book_prob=excluded.is_book_prob,
                        shelf=excluded.shelf, cognitive_load=excluded.cognitive_load,
                        duplicate_of=excluded.duplicate_of, front_digest=excluded.front_digest,
                        toc_json=excluded.toc_json, source_root=excluded.source_root
                    """,
                    (
                        pr["id"],
                        pr["path"],
                        pr["filename"],
                        pr["sha256_head"],
                        title,
                        pr["author"],
                        pr["pages"],
                        pr["size_mb"],
                        pr["avg_chars"],
                        1 if pr["needs_ocr"] else 0,
                        ocr_done,
                        1 if pr["is_book"] else 0,
                        pr["is_book_prob"],
                        user_override,
                        pr["shelf"],
                        pr["cognitive_load"],
                        pr["duplicate_of"],
                        front_digest,
                        json.dumps(pr["toc_preview"]),
                        pr["source_root"],
                        now_iso,
                    ),
                )
                # Preserve reading progress on chapters if already indexed
                has_ch = con.execute("SELECT COUNT(*) FROM chapters WHERE book_id = ?", (pr["id"],)).fetchone()[0]
                if pr["duplicate_of"]:
                    continue
                # Earlier versions stopped at chapter 40. Only append a missing
                # tail on rescan when all existing page ranges still agree.
                if has_ch in (0, 40):
                    chs = self._build_chapters_for_doc(
                        pr["id"],
                        Path(pr["path"]),
                        pr["toc_raw"],
                        pr.get("extracted_chapters"),
                    )
                    if has_ch:
                        old = con.execute("SELECT start_page, end_page FROM chapters WHERE book_id=? ORDER BY idx",
                                          (pr["id"],)).fetchall()
                        if [tuple(r) for r in old] != [(c["start_page"], c["end_page"]) for c in chs[:has_ch]]:
                            chs = []
                    for ch in chs[has_ch:]:
                        con.execute(
                            """
                            INSERT OR REPLACE INTO chapters (
                                id, book_id, idx, title, start_page, end_page, est_min, source, snippet
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                ch["id"],
                                ch["book_id"],
                                ch["idx"],
                                ch["title"],
                                ch["start_page"],
                                ch["end_page"],
                                ch["est_min"],
                                ch["source"],
                                ch["snippet"],
                            ),
                        )

                if pr["is_book"] and not pr["needs_ocr"]:
                    indexed = con.execute("SELECT 1 FROM page_counts WHERE book=?", (pr["id"],)).fetchone()
                    if not indexed:
                        chapter_search.index_book(con, pr["id"], pr["path"], self.has_search)

        books_found = sum(1 for pr in non_dupes if pr["is_book"])
        filtered_out = sum(1 for pr in non_dupes if not pr["is_book"])
        dupes = sum(1 for pr in probed if pr["duplicate_of"])
        scanned_waiting = sum(1 for pr in non_dupes if pr["needs_ocr"])
        await emit(
            f"Indexed {books_found} books, filtered {filtered_out} non-books, flagged {dupes} duplicate(s) "
            f"({scanned_waiting} scanned PDF(s) ready for Document AI OCR)."
        )
        return {
            "mode": mode,
            "scanned_total": len(probed),
            "books_found": books_found,
            "filtered_out": filtered_out,
            "duplicates": dupes,
            "scanned_needs_ocr": scanned_waiting,
            "prism_ms": prism_ms,
            "elapsed_s": round(time.perf_counter() - t0, 2),
        }

    async def ingest_uploaded_pdf(
        self,
        filename: str,
        pdf_bytes: bytes,
        sarvam: sv.SarvamClient | None = None,
    ) -> dict[str, Any]:
        """Accept a user-uploaded PDF or EPUB in the web UI, triage via Sarvam Prism, recover chapters, and add to shelf."""
        if not pdf_bytes:
            raise ValueError("Upload a valid PDF or EPUB file.")
        is_pdf = pdf_bytes[:5].startswith(b"%PDF-")
        wants_epub = epub_reader.is_epub_filename(filename) or (
            not is_pdf and epub_reader.looks_like_epub_bytes(pdf_bytes)
        )
        if not is_pdf and not wants_epub:
            raise ValueError("Upload a valid PDF or EPUB file.")
        if len(pdf_bytes) > 15 * 1024 * 1024:
            kind = "EPUB" if wants_epub else "PDF"
            raise ValueError(f"{kind} exceeds the 15 MB web upload limit.")

        uploads_dir = self.data_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = _slugify(Path(filename or "uploaded_book").stem)[:64] or "uploaded_book"
        # Match private uploads and active non-demo books by exact SHA-256. Bundled demo copies have a different lifecycle.
        full_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
        digest = full_sha256[:20]
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as con:
            prior = con.execute(
                "SELECT id FROM books WHERE source_root = ? AND sha256_head = ?",
                (str(uploads_dir), digest),
            ).fetchone()
            prior_id = str(prior["id"]) if prior else self._existing_active_fingerprints(con).get(full_sha256)
            if prior_id:
                con.execute("UPDATE books SET active = 1, created_at = ? WHERE id = ?", (now_iso, prior_id))
        if prior_id:
            return {"book": self.get_book(prior_id), "mode": "duplicate"}

        ext = ".epub" if wants_epub else ".pdf"
        dest = uploads_dir / f"{safe_stem}_{digest}{ext}"
        dest.write_bytes(pdf_bytes)

        if wants_epub:
            try:
                probe = self._probe_epub(dest, str(uploads_dir))
            except epub_reader.EpubError as exc:
                dest.unlink(missing_ok=True)
                raise ValueError(str(exc)) from exc
            except Exception as exc:
                dest.unlink(missing_ok=True)
                raise ValueError("Could not read this EPUB file. Check that it is an unencrypted, valid EPUB 2/3 book.") from exc
            display_filename = epub_reader.ensure_epub_filename(filename, fallback_stem=safe_stem)
        else:
            probe = self._probe_pdf(dest, str(uploads_dir))
            if not probe:
                dest.unlink(missing_ok=True)
                raise ValueError("PDF must have at least 4 readable, unencrypted pages.")
            display_filename = filename or dest.name

        probe["filename"] = display_filename
        dest_stem_title = _clean_filename_title(dest.name)
        clean_orig_title = _clean_filtered_title(display_filename)
        cur_title = (probe.get("title") or "").strip()
        if not cur_title or cur_title == dest_stem_title or digest.lower() in cur_title.lower():
            probe["title"] = clean_orig_title
        pdf_doc_path = Path(probe["path"])
        mode = "offline"
        extracted = []
        if sarvam:
            async with httpx.AsyncClient(timeout=60.0) as http:
                try:
                    tri = await sarvam.triage_batch(http, [probe])
                    probe.update(tri["items"][0])
                    mode = "live"
                except (sv.SarvamAPIError, httpx.HTTPError):
                    pass
                if mode == "live" and probe["is_book"] and not probe["toc_raw"] and not probe["needs_ocr"]:
                    try:
                        with fitz.open(pdf_doc_path) as doc:
                            pages_txt = [
                                f"[Page {i + 1}] {' '.join(doc[i].get_text('text').split())[:950]}"
                                for i in range(min(10, len(doc)))
                            ]
                        toc_res = await sarvam.extract_toc(http, "\n".join(pages_txt))
                        extracted = toc_res.get("chapters") or []
                        if _is_meaningful_meta_title(toc_res.get("title") or ""):
                            probe["title"] = str(toc_res["title"])[:100]
                        if toc_res.get("author") and not probe["author"]:
                            probe["author"] = str(toc_res["author"])[:80]
                    except (sv.SarvamAPIError, httpx.HTTPError):
                        pass
        if mode == "offline":
            probe.update(_offline_triage(probe))

        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO books (
                    id, path, filename, sha256_head, title, author, pages, size_mb,
                    avg_chars, needs_ocr, ocr_done, is_book, is_book_prob, user_override,
                    shelf, cognitive_load, duplicate_of, front_digest, toc_json, source_root, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    probe["id"],
                    probe["path"],
                    display_filename,
                    digest,
                    probe["title"],
                    probe["author"],
                    probe["pages"],
                    probe["size_mb"],
                    probe["avg_chars"],
                    1 if probe["needs_ocr"] else 0,
                    1 if probe["is_book"] else 0,
                    probe["is_book_prob"],
                    probe["shelf"],
                    probe["cognitive_load"],
                    probe["front_digest"],
                    json.dumps(probe["toc_preview"]),
                    str(uploads_dir),
                    now_iso,
                ),
            )
            con.execute("DELETE FROM chapters WHERE book_id = ?", (probe["id"],))
            chs = self._build_chapters_for_doc(probe["id"], pdf_doc_path, probe["toc_raw"], extracted)
            for ch in chs:
                con.execute(
                    """
                    INSERT OR REPLACE INTO chapters (
                        id, book_id, idx, title, start_page, end_page, est_min, source, snippet
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ch["id"],
                        ch["book_id"],
                        ch["idx"],
                        ch["title"],
                        ch["start_page"],
                        ch["end_page"],
                        ch["est_min"],
                        ch["source"],
                        ch["snippet"],
                    ),
                )
            if probe["is_book"] and not probe["needs_ocr"]:
                chapter_search.index_book(con, probe["id"], str(pdf_doc_path), self.has_search)
        return {
            "book": self.get_book(probe["id"]),
            "mode": mode,
            "prism_is_book": bool(probe["is_book"]),
            "prism_prob": probe["is_book_prob"],
        }

    async def rescue_scanned_book(
        self,
        book_id: str,
        sarvam: sv.SarvamClient,
        language: str = "en-IN",
    ) -> dict[str, Any]:
        """Slice pages 1..8 of a scanned 0-text book and rescue title/TOC/triage via Document AI + Prism + 105B."""
        import scan_ocr

        book = self.get_book(book_id)
        if not book:
            raise ValueError("Book not found.")
        path = Path(book["path"])
        with fitz.open(path) as src:
            with fitz.open() as out:
                out.insert_pdf(src, from_page=0, to_page=min(7, len(src) - 1))
                sliced = out.tobytes(deflate=True)

        lang = language if language in sv.LANGUAGE_BY_CODE else "en-IN"
        async with httpx.AsyncClient(timeout=90.0) as http:
            parsed = await scan_ocr.call_parse_pdf_slice(
                sarvam, http, sliced, f"rescue_{path.name[:30]}.pdf", language=lang
            )
            md = str(parsed.get("markdown") or "").strip() or "\n\n---\n\n".join(
                str(p).strip() for p in (parsed.get("pages") or []) if str(p).strip()
            )
            toc_res = await sarvam.extract_toc(http, md)
            new_title = toc_res.get("title") or book["title"]
            if not _is_meaningful_meta_title(new_title):
                new_title = book["title"]
            new_author = str(toc_res.get("author") or book["author"] or "")[:80]
            tri = await sarvam.triage_batch(
                http,
                [
                    {
                        "filename": book["filename"],
                        "pages": book["pages"],
                        "avg_chars": max(300, len(md) // 8),
                        "meta_title": new_title,
                        "toc_preview": [c.get("title", "") for c in (toc_res.get("chapters") or [])[:8]],
                        "front_digest": md[:1200],
                    }
                ],
            )
            t_item = tri["items"][0]

        with self._conn() as con:
            con.execute(
                """
                UPDATE books
                SET title = ?, author = ?, front_digest = ?, ocr_done = 1,
                    is_book = ?, is_book_prob = ?, shelf = ?, cognitive_load = ?
                WHERE id = ?
                """,
                (
                    new_title[:100],
                    new_author,
                    md[:2500],
                    1 if t_item["is_book"] else 0,
                    t_item["is_book_prob"],
                    t_item["shelf"],
                    t_item["cognitive_load"],
                    book_id,
                ),
            )
            extracted = toc_res.get("chapters") or []
            has_history = con.execute(
                """SELECT 1 FROM chapters WHERE book_id = ?
                   AND (last_read_page > 0 OR completed_at IS NOT NULL OR next_review_at IS NOT NULL) LIMIT 1""",
                (book_id,),
            ).fetchone()
            if extracted and not has_history:
                con.execute("DELETE FROM chapters WHERE book_id = ?", (book_id,))
                chs = self._build_chapters_for_doc(book_id, path, [], extracted)
                for ch in chs:
                    con.execute(
                        """
                        INSERT OR REPLACE INTO chapters (
                            id, book_id, idx, title, start_page, end_page, est_min, source, snippet
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ch["id"], ch["book_id"], ch["idx"], ch["title"], ch["start_page"], ch["end_page"], ch["est_min"], ch["source"], ch["snippet"]),
                    )
            scan_ocr.record_book_language(con, book_id, lang)
        return {
            "book": self.get_book(book_id),
            "docai_s": parsed.get("elapsed_s", 0.0),
            "chars_recovered": len(md),
            "language": lang,
        }

    @staticmethod
    def _summarize_book_chapters(chapters: list[dict[str, Any]]) -> dict[str, Any]:
        unfinished = [c for c in chapters if not c["completed_at"]]
        last_finish = max((c["completed_at"] or "" for c in chapters), default="")
        # After finishing, return to the earliest unfinished chapter until another is opened.
        next_ch = max(unfinished, key=lambda c: max(last_finish, c["opened_at"] or ""), default=None)
        remaining = 0.0
        for ch in unfinished:
            span = ch["end_page"] - ch["start_page"] + 1
            pages_left = ch["end_page"] - max(ch["start_page"], ch["last_read_page"]) + 1
            remaining += ch["est_min"] * pages_left / span
        return {
            "chapter_count": len(chapters),
            "completed_chapters": len(chapters) - len(unfinished),
            "resume_page": next_ch["last_read_page"] if next_ch else None,
            "remaining_minutes": math.ceil(remaining),
            "next_chapter_id": next_ch["id"] if next_ch else None,
            "min_est": min((c["est_min"] for c in chapters), default=10),
            "max_est": max((c["est_min"] for c in chapters), default=20),
        }

    def get_library_state(self) -> dict[str, Any]:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM books WHERE active = 1 ORDER BY is_book DESC, cognitive_load ASC, title ASC").fetchall()]
            chapters_by_book = {}
            for c in con.execute("""
                SELECT id, book_id, idx, title, start_page, end_page, est_min, completed_at,
                       last_read_page, opened_at, substr(snippet, 1, 150) AS opening FROM chapters WHERE book_id IN (SELECT id FROM books WHERE active = 1) ORDER BY idx
            """):
                chapters_by_book.setdefault(c["book_id"], []).append(dict(c))
            bookmarks = {r["book_id"]: dict(r) for r in con.execute(
                "SELECT m.* FROM bookmarks m JOIN chapters c ON m.chapter_id = c.id"
            )}
            due_rows = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.id AS chapter_id, c.book_id, c.idx, c.title AS chapter_title,
                           COALESCE(r.start_page, c.start_page) AS start_page,
                           COALESCE(r.end_page, c.end_page) AS end_page,
                           c.est_min, c.next_review_at, c.last_recall_score, b.title AS book_title, b.shelf
                    FROM chapters c JOIN books b ON b.id = c.book_id AND b.active = 1
                    LEFT JOIN recalls r ON r.id = (SELECT MAX(id) FROM recalls WHERE chapter_id = c.id)
                    WHERE c.next_review_at IS NOT NULL AND c.next_review_at <= ?
                    ORDER BY c.next_review_at ASC
                    """,
                    (now_iso,),
                ).fetchall()
            ]
            recent_recalls = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT COALESCE(r.start_page, c.start_page) AS start_page,
                           COALESCE(r.end_page, c.end_page) AS end_page,
                           r.*, b.title AS book_title, c.title AS chapter_title
                    FROM recalls r
                    JOIN books b ON b.id = r.book_id AND b.active = 1
                    JOIN chapters c ON c.id = r.chapter_id
                    ORDER BY r.id DESC LIMIT 20
                    """
                ).fetchall()
            ]

        books: list[dict[str, Any]] = []
        filtered: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        shelves: dict[str, int] = {}
        demo_dir = (Path(__file__).resolve().parent / "demo_library").resolve()

        for r in rows:
            r.update(self._summarize_book_chapters(chapters_by_book.get(r["id"], [])))
            r["bookmark"] = bookmarks.get(r["id"])
            r_root = None
            if r.get("source_root"):
                try:
                    r_root = Path(r["source_root"]).resolve()
                except OSError:
                    r_root = None
            r["sample"] = bool(r_root and (r_root == demo_dir or r_root.name == "demo_library"))
            r["cover_url"] = f"/api/books/{r['id']}/cover"
            r["shelf_label"] = sv.SHELF_LABELS.get(r["shelf"], r["shelf"])
            eff_is_book = (r["user_override"] == "book") or (r["user_override"] is None and bool(r["is_book"]))
            r["effective_is_book"] = eff_is_book

            if r["duplicate_of"]:
                duplicates.append(r)
            elif eff_is_book:
                if _UPLOAD_HASH_TAIL_RE.search(r.get("title") or ""):
                    r["title"] = _clean_filtered_title(r["filename"], r["title"])
                books.append(r)
                shelves[r["shelf"]] = shelves.get(r["shelf"], 0) + 1
            else:
                r["title"] = _clean_filtered_title(r["filename"], r.get("title") or "")
                r["filter_reason"] = _describe_filter_reason(r)
                filtered.append(r)

        for rec in recent_recalls:
            rec["nailed"] = json.loads(rec.pop("nailed_json", "[]"))
            rec["missed"] = json.loads(rec.pop("missed_json", "[]"))
            raw_echo = rec.pop("echo_json", "") or ""
            try:
                rec["echo"] = json.loads(raw_echo) if raw_echo.strip() else None
            except Exception:
                rec["echo"] = None

        # Newly uploaded and personal books appear first on "Your shelf" ahead of samples; unrescued scans trail within each tier.
        books.sort(key=lambda b: (b.get("title") or "").lower())
        books.sort(
            key=lambda b: (
                max(str(b.get("last_opened_at") or ""), str(b.get("created_at") or ""))
                if not b.get("sample")
                else str(b.get("last_opened_at") or "")
            ),
            reverse=True,
        )
        books.sort(
            key=lambda b: (
                1 if b.get("sample") else 0,
                1 if (b.get("needs_ocr") and not b.get("ocr_done")) else 0,
            )
        )

        # Keep a reader's place even when a memory check is due; personal books take priority over bundled samples.
        visible = {b["id"] for b in books}
        due_rows = [d for d in due_rows if d["book_id"] in visible]
        featured = None
        book = max(
            (b for b in books if b["next_chapter_id"]),
            # Personal books take priority over samples; give a fresh demo reader a complete short story to finish.
            key=lambda b: (
                not b["sample"],
                not (b["needs_ocr"] and not b["ocr_done"]),
                max(b["last_opened_at"] or "", b["created_at"] if not b["sample"] else ""),
                b["sample"] and b["filename"] == "ferry.pdf",
                b["chapter_count"],
            ),
            default=None,
        )
        if book:
            chapters = chapters_by_book[book["id"]]
            pick = next(c for c in chapters if c["id"] == book["next_chapter_id"])
            if pick["last_read_page"]:
                pages = pick["end_page"] - pick["start_page"] + 1
                left = pick["end_page"] - pick["last_read_page"] + 1
                pick["est_min"] = max(1, math.ceil(pick["est_min"] * left / pages))
            resumed = pick["last_read_page"] and (pick["last_read_page"] > pick["start_page"] or pick["start_page"] == pick["end_page"])
            featured = {"mode": "continue" if resumed else "pick", "pick": pick, "alts": []}
        elif due_rows:
            due = due_rows[0]
            book = next(b for b in books if b["id"] == due["book_id"])
            pick = dict(id=due["chapter_id"], book_id=book["id"], idx=due["idx"], title=due["chapter_title"],
                        start_page=due["start_page"], end_page=due["end_page"], est_min=1)
            featured = {"mode": "due", "pick": pick, "alts": []}
        if featured:
            featured["chapter_count"] = book["chapter_count"]
            pick.update(book_title=book["title"], author=book["author"], cover_url=book["cover_url"],
                        shelf_label=book["shelf_label"])

        return {
            "books": books,
            "filtered": filtered,
            "duplicates": duplicates,
            "due": due_rows,
            "recalls": recent_recalls,
            "featured": featured,
            "shelves": [
                {"id": k, "label": sv.SHELF_LABELS.get(k, k), "count": v}
                for k, v in sorted(shelves.items(), key=lambda kv: kv[1], reverse=True)
            ],
            "memory_dir": str(self.memory_dir),
        }

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        with self._conn() as con:
            row = con.execute("SELECT * FROM books WHERE id = ? AND active = 1", (book_id,)).fetchone()
            if not row:
                return None
            book = dict(row)
            eff_is_book = (book["user_override"] == "book") or (book["user_override"] is None and bool(book["is_book"]))
            if not eff_is_book:
                book["title"] = _clean_filtered_title(book["filename"], book.get("title") or "")
                book["filter_reason"] = _describe_filter_reason(book)
            elif _UPLOAD_HASH_TAIL_RE.search(book.get("title") or ""):
                book["title"] = _clean_filtered_title(book["filename"], book["title"])
            book["cover_url"] = f"/api/books/{book['id']}/cover"
            book["shelf_label"] = sv.SHELF_LABELS.get(book["shelf"], book["shelf"])
            chs = [
                dict(c)
                for c in con.execute("SELECT * FROM chapters WHERE book_id = ? ORDER BY idx ASC", (book_id,)).fetchall()
            ]
            book.update(self._summarize_book_chapters(chs))
            book["chapters"] = chs
            return book

    def set_user_override(self, book_id: str, override: str | None) -> dict[str, Any]:
        with self._conn() as con:
            if override == "book":
                con.execute(
                    "UPDATE books SET user_override = 'book', shelf = CASE WHEN shelf IN ('nonbook_noise','academic_paper') THEN 'fiction_narrative' ELSE shelf END WHERE id = ?",
                    (book_id,),
                )
                row = con.execute("SELECT path, needs_ocr FROM books WHERE id = ?", (book_id,)).fetchone()
                if row and not row["needs_ocr"] and Path(row["path"]).is_file():
                    if not con.execute("SELECT 1 FROM page_counts WHERE book = ?", (book_id,)).fetchone():
                        chapter_search.index_book(con, book_id, row["path"], self.has_search)
            elif override == "hide":
                con.execute("UPDATE books SET user_override = 'hide' WHERE id = ?", (book_id,))
            else:
                con.execute("UPDATE books SET user_override = NULL WHERE id = ?", (book_id,))
        return self.get_library_state()

    def save_chapter_progress(self, chapter_id: str, page: int) -> dict[str, Any]:
        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        clamped = max(int(ch["start_page"]), min(int(ch["end_page"]), int(page)))
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as con:
            con.execute("UPDATE chapters SET last_read_page = ?, opened_at = ? WHERE id = ?", (clamped, now_iso, chapter_id))
            con.execute("UPDATE books SET last_opened_at = ? WHERE id = ?", (now_iso, ch["book_id"]))
        return {"chapter_id": chapter_id, "last_read_page": clamped}

    def finish_chapter(self, chapter_id: str) -> dict[str, Any]:
        with self._conn() as con:
            row = con.execute(
                "SELECT book_id, completed_at, last_read_page, end_page FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if not row:
                raise ValueError("Chapter not found.")
            if not row["completed_at"] or row["last_read_page"] != row["end_page"]:
                now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
                con.execute(
                    "UPDATE chapters SET completed_at = COALESCE(completed_at, ?), last_read_page = end_page WHERE id = ?",
                    (now_iso, chapter_id),
                )
                con.execute("UPDATE books SET last_opened_at = ? WHERE id = ?", (now_iso, row["book_id"]))
        return self.get_library_state()

    def reopen_chapter(self, chapter_id: str) -> dict[str, Any]:
        with self._conn() as con:
            row = con.execute(
                """SELECT c.book_id, c.completed_at FROM chapters c JOIN books b ON b.id = c.book_id AND b.active = 1
                   WHERE c.id = ?""", (chapter_id,),
            ).fetchone()
            if not row:
                raise ValueError("Chapter not found.")
            if row["completed_at"]:
                now = dt.datetime.now(dt.timezone.utc).isoformat()
                con.execute("UPDATE chapters SET completed_at = NULL, opened_at = ? WHERE id = ?", (now, chapter_id))
                con.execute("UPDATE books SET last_opened_at = ? WHERE id = ?", (now, row["book_id"]))
        return self.get_library_state()

    def bookmark(self, chapter_id: str, page: int, block_idx: int | None) -> dict[str, Any]:
        ch = self.get_chapter(chapter_id)
        if not ch or not ch["start_page"] <= page <= ch["end_page"]:
            raise ValueError("Page outside this chapter.")
        with self._conn() as con:
            if block_idx is None:
                con.execute("DELETE FROM bookmarks WHERE book_id = ?", (ch["book_id"],))
            else:
                with fitz.open(ch["book_path"]) as doc:
                    blocks, _ = _extract_page_elements(doc[page - 1])
                if not blocks:
                    blocks = cached_ocr_blocks(ch, page)
                if not 0 <= block_idx < len(blocks):
                    raise ValueError("Paragraph not found.")
                con.execute("INSERT OR REPLACE INTO bookmarks VALUES (?, ?, ?, ?, ?)",
                            (ch["book_id"], chapter_id, page, block_idx, blocks[block_idx]["text"]))
        return self.get_library_state()

    def get_chapter_vocab(self, chapter: dict[str, Any]) -> list[str]:
        """Extract fast deterministic technical/proper-noun vocabulary hints for Sarvam Dictate without requiring recap first."""
        src = (chapter.get("title") or "") + " " + (chapter.get("snippet") or "")
        try:
            with fitz.open(chapter["book_path"]) as doc:
                end = min(chapter["end_page"], chapter["start_page"] + 3, len(doc))
                for p in range(chapter["start_page"], end + 1):
                    src += " " + doc[p - 1].get_text("text")[:1200]
        except Exception:
            pass
        stop = {"CHAPTER", "SECTION", "PAGE", "PART", "FROM", "WITH", "THAT", "THIS", "THEIR", "WHEN", "WHAT"}
        terms = [
            t
            for t in dict.fromkeys(re.findall(r"\b[A-Z]{2,7}\b|\b[A-Z][a-z]{4,}(?:-[A-Z][a-z]+)?\b", src))
            if t.upper() not in stop
        ]
        return terms[:12]

    def get_chapter(self, chapter_id: str) -> dict[str, Any] | None:
        import scan_ocr

        with self._conn() as con:
            row = scan_ocr.fetch_chapter_row(con, chapter_id)
            if not row:
                return None
            out = dict(row)
            out["vocab_hints"] = self.get_chapter_vocab(out)
            return out

    def get_cover_path(self, book_id: str) -> Path | None:
        p = self.covers_dir / f"{book_id}.jpg"
        with self._conn() as con:
            row = con.execute("SELECT path, filename FROM books WHERE id = ? AND active = 1", (book_id,)).fetchone()
        if row and not epub_reader.is_epub_filename(row["filename"]):
            pdf_path = Path(str(row["path"]))
            if pdf_path.is_file():
                try:
                    if (not p.is_file()) or (pdf_path.stat().st_mtime_ns > p.stat().st_mtime_ns):
                        with fitz.open(pdf_path) as doc:
                            if not doc.is_encrypted and len(doc) >= 1:
                                self._render_pdf_cover(doc, p)
                        for key in [k for k in _PAGE_CACHE if k[0] == str(pdf_path)]:
                            _PAGE_CACHE.pop(key, None)
                except Exception:
                    pass
        return p if p.is_file() else None

    def render_page_png(self, book_id: str, page_1based: int, dpi: int = 165) -> bytes:
        book = self.get_book(book_id)
        if not book:
            raise FileNotFoundError("Book not found.")
        key = (book["path"], page_1based, dpi)
        if key in _PAGE_CACHE:
            _PAGE_CACHE.move_to_end(key)
            return _PAGE_CACHE[key]
        with fitz.open(book["path"]) as doc:
            idx = max(0, min(len(doc) - 1, page_1based - 1))
            pix = doc[idx].get_pixmap(dpi=dpi, alpha=False)
            data = pix.tobytes("png")
        _PAGE_CACHE[key] = data
        if len(_PAGE_CACHE) > _PAGE_CACHE_MAX:
            _PAGE_CACHE.popitem(last=False)
        return data

    def _ground_quote_and_page(
        self,
        chapter: dict[str, Any],
        raw_quote: str,
        claimed_page: int,
    ) -> tuple[str, int, list[dict[str, float]], float]:
        """Verify quote against actual PDF/OCR pages in chapter range and return (quote, page, rects_pct, focus_y)."""
        import recall_verification as rv

        return rv.ground_quote_and_page(chapter, raw_quote, claimed_page)

    def extract_chapter_text_tagged(self, chapter: dict[str, Any], max_pages: int = 12) -> str:
        """Extract bounded, evenly-sampled [Page N] text across a chapter (digital or OCR reflow)."""
        import recall_verification as rv

        return rv.extract_chapter_text_tagged(chapter, max_pages=max_pages)

    async def recommend_chapters(
        self,
        intent: str,
        sarvam: sv.SarvamClient | None = None,
        max_minutes: int | None = None,
        wpm: int = 220,
        shelf_paces: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Rank chapters and fit consecutive whole-page sittings across active books (offline or single-pass Sarvam Prism)."""
        import ranking as rk

        t0 = time.perf_counter()
        wpm = max(1, int(wpm or rk.WORDS_PER_MINUTE))
        parsed = rk.parse_intent(intent, max_minutes=max_minutes)
        max_minutes = parsed["budget_minutes"]

        with self._conn() as con:
            rows = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.id, c.book_id, c.idx, c.title, c.start_page, c.end_page, c.est_min,
                           c.snippet, c.completed_at, c.next_review_at, c.last_read_page, c.opened_at,
                           b.path AS book_path, b.title AS book_title, b.author, b.shelf,
                           b.cognitive_load, b.needs_ocr, b.ocr_done
                    FROM chapters c
                    JOIN books b ON b.id = c.book_id
                    WHERE b.duplicate_of IS NULL
                      AND b.active = 1
                      AND ((b.user_override = 'book') OR (b.user_override IS NULL AND b.is_book = 1))
                    ORDER BY b.title ASC, c.idx ASC
                    """
                ).fetchall()
            ]

            counts_by_path = {}
            for ch in rows:
                path = ch["book_path"]
                if path not in counts_by_path:
                    counts_by_path[path] = dict(enumerate(chapter_search.word_counts(con, ch["book_id"]), 1))
            if self.has_search:
                chapter_search.find_matches(con, rows, parsed["topic_tokens"])
                if len(parsed["specific_topic_tokens"]) == 1 and rk.should_abstain_topical(rows, parsed):
                    tok = parsed["specific_topic_tokens"][0]
                    if len(tok) >= 3 and re.fullmatch(r"[a-z0-9]+", tok):
                        by_book: dict[str, list[dict[str, Any]]] = {}
                        for ch in rows:
                            if ch["shelf"] != "fiction_narrative":
                                by_book.setdefault(ch["book_id"], []).append(ch)
                        for hit in con.execute(
                            "SELECT book, page FROM passages WHERE passages MATCH ? ORDER BY rank LIMIT 80",
                            (f'"{tok}"',),
                        ):
                            for ch in by_book.get(hit["book"], []):
                                start = ch["start_page"] if ch["completed_at"] else ch["last_read_page"] or ch["start_page"]
                                if start <= hit["page"] <= ch["end_page"]:
                                    if not ch.get("matched_phrase"):
                                        ch.update(matched_phrase=tok, matched_page=hit["page"])
                                    break

        total_rows = len(rows)
        rows = rk.annotate_progression(rows)

        if not parsed["wants_review"]:
            unread = [r for r in rows if r["completed_at"] is None]
            if unread:
                rows = unread

        rows, emptied_by_exclusion = rk.filter_exclusions(rows, parsed)

        if not rows or (max_minutes is not None and max_minutes <= 0):
            return {
                "picks": [],
                "max_minutes": max_minutes,
                "reason": rk.build_empty_reason(
                    total_rows=total_rows,
                    emptied_by_exclusion=emptied_by_exclusion,
                    max_minutes=max_minutes,
                ),
                "pool_size": 0,
                "book_count": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "mode": "empty",
            }

        loose = rk.should_abstain_topical(rows, parsed)
        if loose:
            with self._conn() as con:
                filt_rows = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT b.id, b.filename, b.title, b.author, b.shelf, b.user_override,
                               b.needs_ocr, b.front_digest, b.toc_json,
                               GROUP_CONCAT(COALESCE(c.title, '') || ' ' || COALESCE(c.snippet, ''), ' ') AS chapter_text
                        FROM books b
                        LEFT JOIN chapters c ON c.book_id = b.id
                        WHERE b.duplicate_of IS NULL
                          AND b.active = 1
                          AND (b.user_override = 'hide' OR (b.user_override IS NULL AND b.is_book = 0))
                        GROUP BY b.id
                        """
                    ).fetchall()
                ]
            for fr in filt_rows:
                fr["title"] = _clean_filtered_title(fr["filename"], fr.get("title") or "")
                fr["filter_reason"] = _describe_filter_reason(fr)
            filtered_matches = rk.match_filtered_documents(filt_rows, parsed)
        # No page uses these words. Prism can still find the nearest meaning, shown as only the closest.
        if loose and (filtered_matches or not sarvam):
            return {
                "picks": [],
                "abstained": True,
                "filtered_matches": filtered_matches,
                "max_minutes": max_minutes,
                "reason": rk.build_abstention_reason(parsed, filtered_matches),
                "pool_size": 0,
                "book_count": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "mode": "empty",
            }

        mode = "offline"
        page_words_cache = counts_by_path
        pool: dict[str, dict[str, Any]] = {c["id"]: c for c in rows}
        fitted: dict[str, dict[str, Any]] = {}
        ranked: list[tuple[str, float]] = []

        if sarvam:
            fitted = rk.select_prism_pool(
                intent,
                rows,
                max_minutes=max_minutes,
                wpm=wpm,
                limit=180,
                shelf_paces=shelf_paces,
                parsed=parsed,
                page_words_cache=page_words_cache,
            )
            pool = fitted
            if len(pool) >= 2:
                try:
                    async with httpx.AsyncClient(timeout=45.0) as http:
                        res = await sarvam.rank_chapters(http, intent, list(pool.values()))
                    ranked = res["ranked"]
                    mode = "live"
                except (sv.SarvamAPIError, httpx.HTTPError):
                    pool = {c["id"]: c for c in rows}
                    fitted = {}
                    mode = "offline"
            elif len(pool) == 1:
                only_id = next(iter(pool))
                ranked = [(only_id, 1.0)]
                mode = "live"

        if mode == "offline" and pool:
            ranked = _offline_rank_chapters(intent, list(pool.values()))

        picks: list[dict[str, Any]] = []
        for cid, prob in ranked:
            if cid not in pool:
                continue
            pace = (shelf_paces or {}).get(pool[cid].get("shelf"), wpm)
            ch = (
                dict(fitted[cid])
                if cid in fitted
                else rk.fit_sitting(pool[cid], max_minutes, pace, page_words_cache=page_words_cache)
            )
            if not ch:
                continue
            if ch.get("matched_page", 0) > ch["end_page"]:
                ch.pop("matched_page")
                ch.pop("matched_phrase")
            ch["reason"] = rk.build_pick_reason(ch, parsed, max_minutes=max_minutes, wpm=pace)
            rk.strip_internal_fields(ch)
            ch.pop("needs_ocr", None)
            ch.pop("ocr_done", None)
            ch.pop("opened_at", None)
            ch["match_prob"] = round(float(prob), 3)
            ch["cover_url"] = f"/api/books/{ch['book_id']}/cover"
            ch["shelf_label"] = sv.SHELF_LABELS.get(ch["shelf"], ch["shelf"])
            picks.append(ch)
            if len(picks) == 4:
                break

        if mode == "live" and picks and hasattr(sarvam, "chapter_hook"):
            winner = picks[0]
            try:
                async with httpx.AsyncClient(timeout=7.0) as http:
                    hook = await sarvam.chapter_hook(
                        http, winner["book_title"], winner["title"], winner.get("snippet") or ""
                    )
                if hook:
                    winner["hook"] = hook
            except (sv.SarvamAPIError, httpx.HTTPError):
                pass

        empty_reason = (
            None
            if picks
            else rk.build_empty_reason(
                total_rows=total_rows,
                emptied_by_exclusion=emptied_by_exclusion,
                max_minutes=max_minutes,
            )
        )
        return {
            "picks": picks,
            "loose": loose,
            "max_minutes": max_minutes,
            "reason": empty_reason,
            "pool_size": len(pool),
            "book_count": len({c["book_id"] for c in pool.values()}),
            "elapsed_ms": max(1, round((time.perf_counter() - t0) * 1000)) if picks else round((time.perf_counter() - t0) * 1000),
            "mode": mode if picks else "empty",
        }

    async def get_chapter_reflow(
        self,
        chapter_id: str,
        sarvam: sv.SarvamClient | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Return Clean Text Markdown for a chapter, merging existing single-page OCR and reflowing missing pages."""
        import scan_ocr

        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")

        lang = scan_ocr.resolve_ocr_language(ch, language)
        offline_any_lang = sarvam is None and language is None
        book_id = str(ch["book_id"])
        existing_raw_md = str(ch.get("reflow_md") or "")
        with self._conn() as con:
            known_ocr, stale_ocr = scan_ocr.load_book_ocr_pages(
                con, book_id, lang, allow_any_language=offline_any_lang
            )
        reflow_pages = {
            p: body
            for p, body in scan_ocr.parse_valid_reflow_pages(existing_raw_md).items()
            if p not in stale_ocr
        }

        with fitz.open(ch["book_path"]) as doc:
            start_p = int(ch["start_page"])
            end_p = min(int(ch["end_page"]), len(doc))
            if end_p < start_p:
                return {"markdown": "", "source": "local_text", "elapsed_s": 0.0}

            raw_texts: dict[int, str] = {}
            digital_pages: dict[int, str] = {}
            page_has_img: dict[int, bool] = {}
            for p in range(start_p, end_p + 1):
                pg = doc[p - 1]
                _, paras = _extract_page_elements(pg)
                raw_txt = _STRIP_GLYPHS_RE.sub("", pg.get_text("text")).strip()
                raw_texts[p] = raw_txt
                has_img = bool(pg.get_images())
                page_has_img[p] = has_img
                char_total = sum(len(x) for x in paras)
                if char_total >= 35 or len(raw_txt) >= 90 or (paras and not ch.get("needs_ocr") and not has_img):
                    digital_pages[p] = "\n\n".join(paras).strip() if paras else raw_txt

        avg_c = sum(len(t) for t in raw_texts.values()) // max(1, len(raw_texts))
        page_bodies: dict[int, str] = {}
        missing_ocr: list[int] = []
        used_existing_cache = False

        for p in range(start_p, end_p + 1):
            if p in digital_pages:
                page_bodies[p] = digital_pages[p]
            elif p in known_ocr:
                page_bodies[p] = known_ocr[p]
                used_existing_cache = True
            elif p in reflow_pages:
                page_bodies[p] = reflow_pages[p]
                used_existing_cache = True
            elif ch.get("needs_ocr") or page_has_img.get(p) or avg_c < 90:
                missing_ocr.append(p)
            elif raw_texts.get(p):
                page_bodies[p] = raw_texts[p]

        if not missing_ocr:
            md = scan_ocr.format_reflow_pages(page_bodies, start_p, end_p)
            was_cached = bool(md) and (md == existing_raw_md.strip() or used_existing_cache)
            if md and md != existing_raw_md:
                with self._conn() as con:
                    con.execute("UPDATE chapters SET reflow_md = ? WHERE id = ?", (md, chapter_id))
            elif not md and scan_ocr.is_placeholder(existing_raw_md):
                with self._conn() as con:
                    con.execute("UPDATE chapters SET reflow_md = '' WHERE id = ?", (chapter_id,))
            if not md:
                return {"markdown": scan_ocr.PLACEHOLDER_TEXT, "source": "local_text", "elapsed_s": 0.0}
            return {
                "markdown": md,
                "source": "cached" if was_cached else "local_text",
                "elapsed_s": 0.0 if was_cached else 0.02,
            }

        if not sarvam:
            md = scan_ocr.format_reflow_pages(page_bodies, start_p, end_p)
            if md:
                if md != existing_raw_md:
                    with self._conn() as con:
                        con.execute("UPDATE chapters SET reflow_md = ? WHERE id = ?", (md, chapter_id))
                return {
                    "markdown": md,
                    "source": "cached" if used_existing_cache else "local_text",
                    "elapsed_s": 0.0,
                }
            if scan_ocr.is_placeholder(existing_raw_md) and existing_raw_md:
                with self._conn() as con:
                    con.execute("UPDATE chapters SET reflow_md = '' WHERE id = ?", (chapter_id,))
            return {"markdown": scan_ocr.PLACEHOLDER_TEXT, "source": "local_text", "elapsed_s": 0.02}

        newly_ocred: dict[int, str] = {}
        total_elapsed = 0.0
        async with httpx.AsyncClient(timeout=90.0) as http:
            for offset in range(0, len(missing_ocr), scan_ocr.MAX_REFLOW_SLICE_PAGES):
                batch = missing_ocr[offset : offset + scan_ocr.MAX_REFLOW_SLICE_PAGES]
                sliced = scan_ocr.slice_pdf_pages(ch["book_path"], batch)
                res = await scan_ocr.call_parse_pdf_slice(
                    sarvam, http, sliced, f"reflow_{chapter_id}_{batch[0]}_{batch[-1]}.pdf", language=lang
                )
                total_elapsed += float(res.get("elapsed_s") or 0.0)
                mapped, expected_non_empty = scan_ocr.extract_strict_slice_pages(res, batch)
                if mapped is None:
                    # One or more pages in the multi-page slice were blank; disambiguate 1-by-1 so later pages never shift.
                    disambiguated: dict[int, str] = {}
                    actual_non_empty = 0
                    for single_p in batch:
                        s_bytes = scan_ocr.slice_pdf_pages(ch["book_path"], [single_p])
                        s_res = await scan_ocr.call_parse_pdf_slice(
                            sarvam, http, s_bytes, f"page_{chapter_id}_{single_p}.pdf", language=lang
                        )
                        total_elapsed += float(s_res.get("elapsed_s") or 0.0)
                        s_map, s_non_empty = scan_ocr.extract_strict_slice_pages(s_res, [single_p])
                        assert s_map is not None
                        disambiguated[single_p] = s_map[single_p]
                        actual_non_empty += s_non_empty
                    if actual_non_empty != expected_non_empty:
                        raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
                    mapped = disambiguated
                newly_ocred.update(mapped)

        page_bodies.update(newly_ocred)
        with self._conn() as con:
            persisted_ocr_md = scan_ocr.persist_ocr_pages(
                con, book_id, lang, newly_ocred, target_chapter_id=chapter_id
            )
            full_md = scan_ocr.format_reflow_pages(page_bodies, start_p, end_p)
            if full_md and full_md != persisted_ocr_md:
                con.execute("UPDATE chapters SET reflow_md = ? WHERE id = ?", (full_md, chapter_id))
            else:
                full_md = persisted_ocr_md
        return {"markdown": full_md, "source": "document_ai", "elapsed_s": round(total_elapsed, 2)}

    async def get_page_clean_text(
        self,
        chapter_id: str,
        page: int,
        sarvam: sv.SarvamClient | None = None,
        language: str | None = None,
    ) -> str:
        """Extract clean multi-paragraph text for ONE specific page (digital PyMuPDF or cached/lazy 1-page Document AI)."""
        import scan_ocr

        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        book_pages = int(ch["book_pages"])
        if page < 1 or page > book_pages:
            raise ValueError(f"Page {page} is out of range (1..{book_pages}).")

        lang = scan_ocr.resolve_ocr_language(ch, language)
        offline_any_lang = sarvam is None and language is None
        book_id = str(ch["book_id"])
        with self._conn() as con:
            found_cached, cached_raw = scan_ocr.read_cached_ocr_page(
                con,
                book_id,
                ch.get("reflow_md"),
                page,
                lang,
                allow_any_language=offline_any_lang,
            )
            if found_cached and cached_raw and ch["start_page"] <= page <= ch["end_page"]:
                if not _extract_page_from_reflow_md(ch.get("reflow_md") or "", page):
                    scan_ocr.sync_book_chapters_reflow(con, book_id, lang, target_chapter_id=chapter_id)

        cached_display = (
            scan_ocr.render_clean_page_display(cached_raw, page, _extract_page_from_reflow_md)
            if found_cached
            else ""
        )

        with fitz.open(ch["book_path"]) as doc:
            pg = doc[page - 1]
            _, clean_paras = _extract_page_elements(pg)
            has_images = bool(pg.get_images())

        char_total = sum(len(p) for p in clean_paras)
        if char_total >= 35 or (
            clean_paras and not cached_display and not ch.get("needs_ocr") and not has_images
        ):
            return "\n\n".join(clean_paras)
        if found_cached:
            if cached_display:
                return cached_display
            return "\n\n".join(clean_paras) if clean_paras else ""

        if sarvam:
            async with scan_ocr.page_ocr_lock(book_id, page, lang):
                with self._conn() as con:
                    fresh_ch = scan_ocr.fetch_chapter_row(con, chapter_id)
                    fresh_reflow = str(fresh_ch["reflow_md"] or "") if fresh_ch else ""
                    found_now, cached_now = scan_ocr.read_cached_ocr_page(
                        con, book_id, fresh_reflow, page, lang
                    )
                    if found_now and cached_now and ch["start_page"] <= page <= ch["end_page"]:
                        if not _extract_page_from_reflow_md(fresh_reflow, page):
                            scan_ocr.sync_book_chapters_reflow(con, book_id, lang, target_chapter_id=chapter_id)
                if found_now:
                    disp_now = scan_ocr.render_clean_page_display(
                        cached_now, page, _extract_page_from_reflow_md
                    )
                    return disp_now or ("\n\n".join(clean_paras) if clean_paras else "")

                sliced = scan_ocr.slice_pdf_pages(ch["book_path"], [page])
                async with httpx.AsyncClient(timeout=90.0) as http:
                    parsed = await scan_ocr.call_parse_pdf_slice(
                        sarvam, http, sliced, f"page_{chapter_id}_{page}.pdf", language=lang
                    )
                mapped, _ = scan_ocr.extract_strict_slice_pages(parsed, [page])
                assert mapped is not None
                stored_body = mapped[page]
                with self._conn() as con:
                    scan_ocr.persist_ocr_pages(
                        con, book_id, lang, {page: stored_body}, target_chapter_id=chapter_id
                    )
                display = scan_ocr.render_clean_page_display(
                    stored_body, page, _extract_page_from_reflow_md
                )
                if display:
                    return display
                return "\n\n".join(clean_paras) if clean_paras else ""

        if clean_paras:
            return "\n\n".join(clean_paras)
        return scan_ocr.PLACEHOLDER_TEXT

    async def get_page_blocks(
        self,
        chapter_id: str,
        page: int,
        sarvam: sv.SarvamClient | None = None,
    ) -> dict[str, Any]:
        """Extract normalized `%` spatial paragraph blocks for a page + <=1 zero-token Sarvam Prism crux signal."""
        t0 = time.perf_counter()
        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        book_pages = int(ch["book_pages"])
        if page < 1 or page > book_pages:
            raise ValueError(f"Page {page} is out of range (1..{book_pages}).")

        continues: str | None = None
        with fitz.open(ch["book_path"]) as doc:
            raw_blocks, clean_paras = _extract_page_elements(doc[page - 1])
            if (
                clean_paras
                and page < int(ch["end_page"])
                and page < len(doc)
                and not _SENT_END_RE.search(clean_paras[-1])
            ):
                last_p = clean_paras[-1]
                is_last_heading = (
                    (not raw_blocks or raw_blocks[-1]["text"] != last_p)
                    and len(last_p) < 80
                    and (
                        last_p.isupper()
                        or bool(re.match(r"^(?:chapter|section|part|book)\s+[\divxlcdm]+\b", last_p, re.I))
                    )
                )
                if not is_last_heading:
                    next_blocks, next_paras = _extract_page_elements(doc[page])
                    if next_paras:
                        first_next = next_paras[0]
                        is_next_heading = (
                            bool(next_blocks)
                            and next_blocks[0]["text"] != first_next
                            and not _SENT_END_RE.search(first_next)
                            and len(first_next) < 80
                        )
                        if not is_next_heading:
                            rem = _first_sentence_remainder(first_next, max_words=60)
                            if rem:
                                continues = rem

        # Anti-Slop Rule 9: Scanned 0-text PDFs return empty spatial blocks cleanly — never fabricate highlight boxes
        if not raw_blocks:
            return {
                "chapter_id": chapter_id,
                "book_id": ch["book_id"],
                "page": page,
                "needs_ocr": bool(ch.get("needs_ocr")),
                "blocks": [],
                "crux_idx": None,
                "continues": continues,
                "mode": "scanned_empty",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            }

        cache_key = (chapter_id, page)
        if cache_key in self._crux_cache:
            scores, crux_idx = self._crux_cache[cache_key]
            mode = "cached"
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
        elif sarvam and len(raw_blocks) >= 2:
            async with httpx.AsyncClient(timeout=30.0) as http:
                res = await sarvam.score_page_crux(http, [b["text"] for b in raw_blocks])
            scores = res["scores"]
            crux_idx = res["crux_idx"]
            self._crux_cache[cache_key] = (scores, crux_idx)
            mode = "live"
            elapsed_ms = res["elapsed_ms"]
        else:
            scores = [0.0] * len(raw_blocks)
            crux_idx = None
            mode = "single_block" if sarvam else "offline"
            elapsed_ms = int((time.perf_counter() - t0) * 1000)

        # Deterministic Anti-Slop Rule 5 guard: at most ONE crux per page, strictly requiring friction >= 2.4
        valid_scores = [float(scores[i]) if i < len(scores) else 0.0 for i in range(len(raw_blocks))]
        best_i = max(range(len(valid_scores)), key=lambda i: valid_scores[i])
        enforced_crux = best_i if (crux_idx is not None and valid_scores[best_i] >= 2.4) else None

        blocks_out = [
            {
                **b,
                "is_crux": (i == enforced_crux),
                "friction": round(valid_scores[i], 3),
            }
            for i, b in enumerate(raw_blocks)
        ]
        return {
            "chapter_id": chapter_id,
            "book_id": ch["book_id"],
            "page": page,
            "needs_ocr": bool(ch.get("needs_ocr")),
            "blocks": blocks_out,
            "crux_idx": enforced_crux,
            "continues": continues,
            "mode": mode,
            "elapsed_ms": elapsed_ms,
        }

    async def unfold_chapter_paragraph(
        self,
        chapter_id: str,
        *,
        page: int,
        block_idx: int,
        paragraph_text: str,
        language_code: str = "en-IN",
        sarvam: sv.SarvamClient | None = None,
    ) -> dict[str, Any]:
        """Spoiler-free bilingual & intuitive unfolding of ONE reader-selected paragraph."""
        t0 = time.perf_counter()
        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        if language_code not in sv.LANGUAGE_BY_CODE:
            raise ValueError(f"Unsupported language code: {language_code}")
        book_pages = int(ch["book_pages"])
        if page < 1 or page > book_pages:
            raise ValueError(f"Page {page} is out of range (1..{book_pages}).")

        para_clean = " ".join((paragraph_text or "").split()).strip()
        if not para_clean:
            raise ValueError("Select a readable paragraph to unfold.")

        # Strictly Spoiler-Free: gather ONLY earlier blocks on this exact page, NEVER later blocks or future pages!
        preceding_parts: list[str] = []
        with fitz.open(ch["book_path"]) as doc:
            page_blocks, _ = _extract_page_elements(doc[page - 1])
        if page_blocks:
            if 0 <= block_idx < len(page_blocks):
                preceding_parts = [b["text"] for b in page_blocks[:block_idx]]
            else:
                probe_prefix = para_clean[:42].lower()
                for i, b in enumerate(page_blocks):
                    if probe_prefix and probe_prefix in b["text"].lower():
                        preceding_parts = [x["text"] for x in page_blocks[:i]]
                        break
        elif ch.get("reflow_md"):
            ref_page = _extract_page_from_reflow_md(ch["reflow_md"], page)
            ref_paras = [p.strip() for p in re.split(r"\n{2,}", ref_page) if p.strip()]
            if 0 <= block_idx < len(ref_paras):
                preceding_parts = ref_paras[:block_idx]
        preceding_text = "\n\n".join(preceding_parts)

        lang_meta = sv.LANGUAGE_BY_CODE[language_code]
        if not sarvam:
            stop = {"CHAPTER", "SECTION", "PAGE", "PART", "FROM", "WITH", "THAT", "THIS", "THEIR", "CRUCIALLY"}
            anchors = [
                t
                for t in dict.fromkeys(
                    re.findall(r"\b[A-Z]{2,7}(?:-[a-zA-Z]+)?\b|\bidempotent\b|\b[A-Z][a-z]{4,}(?:-[A-Z][a-z]+)?\b", para_clean)
                )
                if t.upper() not in stop
            ][:4]
            story = ch["shelf"] == "fiction_narrative"
            gloss = para_clean[:220] if story else f"Key claim on page {page}: {para_clean[:220]}"
            if story:
                anchors = []
            tr_para = (
                ""
                if language_code == "en-IN"
                else f"[{lang_meta['name']} ({lang_meta['native']}) requires SARVAM_API_KEY] {para_clean[:240]}"
            )
            spoken = f"{tr_para} {gloss}".strip()[:460]
            return {
                "page": page,
                "block_idx": block_idx,
                "original_excerpt": para_clean,
                "gloss": gloss,
                "translated_paragraph": tr_para,
                "anchor_terms": anchors,
                "spoken_text": spoken,
                "language_code": language_code,
                "language_name": lang_meta["name"],
                "language_native": lang_meta["native"],
                "model": "offline",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            }

        async with httpx.AsyncClient(timeout=60.0) as http:
            unfold_res = await sarvam.unfold_paragraph(
                http,
                book_title=ch["book_title"],
                chapter_title=ch["title"],
                paragraph_text=para_clean,
                preceding_text=preceding_text,
            )
            gloss_en = unfold_res["gloss"]
            if len(gloss_en.strip()) < 20:
                gloss_en = unfold_res["english_rendering"] or para_clean
            anchors = unfold_res["anchor_terms"]
            preserve = unfold_res["preserve_terms"]
            eng_render = unfold_res["english_rendering"]

            if language_code == "en-IN":
                translated_paragraph = eng_render
                final_gloss = gloss_en
                used_model = "sarvam-105b"
            else:
                scene = self._translation_context(ch, page)
                if preceding_text:
                    scene["before"] = preceding_text[-500:]
                res = await sarvam.translate_paragraphs(
                    http, [para_clean, gloss_en], language_code, preserve_terms=preserve, **scene
                )
                translated_paragraph, final_gloss = res["translations"]
                used_model = res["model"]

        # Read a story's line aloud without commentary.
        commentary = "" if translated_paragraph and ch["shelf"] == "fiction_narrative" else final_gloss
        spoken_text = " ".join(part for part in (translated_paragraph, commentary) if part).strip()[:470]
        return {
            "page": page,
            "block_idx": block_idx,
            "original_excerpt": para_clean,
            "gloss": final_gloss,
            "translated_paragraph": translated_paragraph,
            "anchor_terms": anchors,
            "spoken_text": spoken_text,
            "language_code": language_code,
            "language_name": lang_meta["name"],
            "language_native": lang_meta["native"],
            "model": used_model,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }

    def _translation_context(self, ch: dict[str, Any], page: int) -> dict[str, str]:
        """This page with the lines before it, and a band of nearby pages that says who everyone is."""
        band = (page - 1) // 6 * 6
        with fitz.open(ch["book_path"]) as doc:
            near = {
                p: _extract_page_elements(doc[p - 1])[1]
                for p in range(max(1, band - 1), min(len(doc), band + 8) + 1)
            }
        return {
            "scene": "\n\n".join("\n".join(paras)[:2400] for paras in near.values()),
            "before": " ".join(near.get(page - 1, [])[-3:])[-500:],
        }

    async def translate_chapter(
        self,
        chapter_id: str,
        target_language: str,
        source_language: str = "en-IN",
        sarvam: sv.SarvamClient | None = None,
        page: int | None = None,
    ) -> dict[str, Any]:
        """Translate a specific page (or legacy chapter preview when page is omitted) into any of 10 Indian languages."""
        if target_language not in sv.LANGUAGE_BY_CODE:
            raise ValueError(f"Unsupported language code: {target_language}")
        if page is not None:
            plain = (await self.get_page_clean_text(chapter_id, page, sarvam=sarvam)).strip()
        else:
            ref = await self.get_chapter_reflow(chapter_id, sarvam=sarvam)
            md = ref["markdown"]
            plain = re.sub(r"(?m)^###\s+Page\s+\d+\s*$", "", md).strip()
        lang_meta = sv.LANGUAGE_BY_CODE[target_language]
        paras = [p.strip() for p in re.split(r"\n{2,}", plain) if p.strip()]
        reviewed = [sv.reviewed_translation(p, target_language) for p in paras]
        if page is not None and target_language not in ("en-IN", source_language) and paras and (sarvam or all(reviewed)):
            if all(reviewed):
                res = {"translations": reviewed, "model": "reviewed", "elapsed_ms": 0}
            else:
                async with httpx.AsyncClient(timeout=60.0) as http:
                    res = await sarvam.translate_paragraphs(
                        http, paras, target_language, **self._translation_context(self.get_chapter(chapter_id), page)
                    )
            return {
                "chapter_id": chapter_id,
                "page": page,
                "target_language": target_language,
                "language_name": lang_meta["name"],
                "language_native": lang_meta["native"],
                "translated_text": "\n\n".join(res["translations"]),
                "sources": paras,
                "model": res["model"],
                "elapsed_ms": res["elapsed_ms"],
            }
        if target_language == source_language or not plain:
            return {
                "chapter_id": chapter_id,
                "page": page,
                "target_language": target_language,
                "language_name": lang_meta["name"],
                "language_native": lang_meta["native"],
                "translated_text": plain,
                "model": "passthrough",
                "elapsed_ms": 0,
            }
        if not sarvam:
            preview = plain if page is not None else plain[:1400]
            return {
                "chapter_id": chapter_id,
                "page": page,
                "target_language": target_language,
                "language_name": lang_meta["name"],
                "language_native": lang_meta["native"],
                "translated_text": f"[{lang_meta['name']} ({lang_meta['native']}) translation requires SARVAM_API_KEY]\n\n{preview}",
                "model": "offline",
                "elapsed_ms": 0,
            }
        source_slice = plain if page is not None else plain[:2400]
        max_chunks = 10 if page is not None else 3
        async with httpx.AsyncClient(timeout=60.0) as http:
            res = await sarvam.translate_text(
                http,
                source_slice,
                target_language,
                source_language,
                max_chunks=max_chunks,
            )
        return {
            "chapter_id": chapter_id,
            "page": page,
            "target_language": target_language,
            "language_name": lang_meta["name"],
            "language_native": lang_meta["native"],
            "translated_text": res["translated_text"],
            "model": res["model"],
            "elapsed_ms": res["elapsed_ms"],
        }

    async def get_previously_on(
        self, chapter_id: str, sarvam: sv.SarvamClient | None = None, page: int | None = None,
        language_code: str = "en-IN",
    ) -> dict[str, Any]:
        """A short recap of the pages before this one, in the reader's language when a key is set."""
        recap = await self._recap_in_english(chapter_id, sarvam, page)
        if not sarvam or language_code == "en-IN" or recap["mode"] == "opening":
            return recap
        if language_code not in sv.LANGUAGE_BY_CODE:
            raise ValueError(f"Unsupported language code: {language_code}")
        try:
            async with httpx.AsyncClient(timeout=30.0) as http:
                ch = self.get_chapter(chapter_id)
                done = await sarvam.translate_paragraphs(
                    http, [f"{b['lead']} {b['body']}".strip() for b in recap["beats"]], language_code,
                    **self._translation_context(ch, page or ch["start_page"]),
                )
        except (httpx.HTTPError, sv.SarvamAPIError):
            return recap
        beats = [{"lead": "", "body": t} for t in done["translations"]]
        return {**recap, "beats": beats, "bullets": [b["body"] for b in beats], "language_code": language_code}

    async def _recap_in_english(
        self, chapter_id: str, sarvam: sv.SarvamClient | None, page: int | None
    ) -> dict[str, Any]:
        import tomorrow

        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        resume = ch["start_page"] if page is None else page
        if not ch["start_page"] <= resume <= ch["end_page"]:
            raise ValueError("Page outside this chapter.")
        written = tomorrow.written_recap(ch, resume)
        if written:
            return {"beats": [{"lead": "", "body": s} for s in written], "bullets": written,
                    "key_terms": ["Leela", "Babu"], "elapsed_ms": 0, "mode": "written"}
        with self._conn() as con:
            first = con.execute("SELECT MIN(start_page) FROM chapters WHERE book_id = ?", (ch["book_id"],)).fetchone()[0]
            past_notes = [
                r["takeaway"] or r["transcript"][:160]
                for r in con.execute(
                    """SELECT r.takeaway, r.transcript FROM recalls r JOIN chapters c ON c.id = r.chapter_id
                       WHERE r.book_id = ? AND COALESCE(r.end_page, c.end_page) < ?
                       ORDER BY r.id DESC LIMIT 4""", (ch["book_id"], resume),
                )
            ]
        # The model never receives the unread page or later notes.
        with fitz.open(ch["book_path"]) as doc:
            prior_pages = {
                p: " ".join(_extract_page_elements(doc[p - 1])[1])
                # The first page says who and where; the last few say what just happened.
                for p in sorted({min(first, resume - 1), *range(max(first, resume - 4), resume)}) if p >= first
            }
        prior_text = "\n".join(f"[p.{p}] {text[:1600]}" for p, text in prior_pages.items() if text)
        if not prior_text:
            return {"beats": [], "bullets": ["You’re at the beginning of the book."],
                    "key_terms": [], "elapsed_ms": 0, "mode": "opening"}
        if sarvam:
            try:
                async with httpx.AsyncClient(timeout=30.0) as http:
                    res = await sarvam.previously_on(http, ch["book_title"], ch["title"], prior_text, past_notes)
            except (httpx.HTTPError, sv.SarvamAPIError):
                res = {}
            raw_beats = res.get("beats") or []
            beats: list[dict[str, str]] = []
            for item in raw_beats:
                if isinstance(item, dict):
                    lead = str(item.get("lead") or "").strip().strip("—-:")
                    body = str(item.get("body") or "").strip()
                    if len(body) >= 12 and lead != "..." and body != "...":
                        beats.append({"lead": lead, "body": body})
            if not beats:
                for b in res.get("bullets") or []:
                    s = str(b).strip()
                    if len(s) >= 14 and s != "...":
                        parts = s.split("—", 1) if "—" in s else s.split(":", 1)
                        if len(parts) == 2 and 2 <= len(parts[0].strip()) <= 44:
                            beats.append({"lead": parts[0].strip(), "body": parts[1].strip()})
                        else:
                            beats.append({"lead": "", "body": s})
            beats = beats[:3]
            terms = [str(t).strip() for t in (res.get("key_terms") or []) if len(str(t).strip()) >= 2 and str(t).strip() != "..."][:10]
            if beats:
                return {
                    "beats": beats,
                    "bullets": [f"{b['lead']} — {b['body']}" if b["lead"] else b["body"] for b in beats],
                    "key_terms": terms,
                    "elapsed_ms": res.get("_elapsed_ms", 0),
                    "mode": "live",
                }
        # Without a model, quote the book: where it began, then the lines just before this page.
        def sentences(text: str) -> list[str]:
            parts = re.split(r"(?<=[.!?])\s+", self._clean_snippet(text, ch["title"]))
            return [p.strip() for p in parts if 32 < len(p.strip()) <= 260 and not p.strip().isupper()]

        pages = list(prior_pages.values())
        opening, latest = sentences(pages[0])[:1], sentences(pages[-1])[-2:]
        beats = [{"lead": "Earlier:", "body": s} for s in opening if s not in latest]
        if latest:
            beats.append({"lead": "Just before this page:", "body": " ".join(latest)})
        if not beats:
            beats = [{"lead": "", "body": f"Starting {ch['title']} (pp. {ch['start_page']}–{ch['end_page']})."}]
        stop = {"CHAPTER", "SECTION", "PAGE", "PART", "FROM", "WITH", "THAT", "THIS", "THEIR"}
        terms = [
            t
            for t in dict.fromkeys(re.findall(r"\b[A-Z]{2,6}\b|\b[A-Z][a-z]{4,}\b", prior_text))
            if t.upper() not in stop
        ][:8]
        return {
            "beats": beats,
            "bullets": [f"{b['lead']} — {b['body']}" if b["lead"] else b["body"] for b in beats],
            "key_terms": terms,
            "elapsed_ms": 1,
            "mode": "offline",
        }

    def _export_recall_markdown(
        self,
        ch: dict[str, Any],
        transcript: str,
        depth_score: float,
        nailed: list[str],
        missed: list[dict[str, Any]],
        takeaway: str,
        next_review_date: str,
        echo: dict[str, Any] | None = None,
    ) -> Path:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        slug = _slugify(ch["book_title"])
        md_path = self.memory_dir / f"{slug}.md"
        today = dt.date.today().isoformat()
        if not md_path.is_file():
            header = (
                "---\n"
                f"title: \"{ch['book_title'].replace(chr(34), '')}\"\n"
                f"source_pdf: \"{ch['book_path']}\"\n"
                f"shelf: {ch['shelf']}\n"
                f"updated: {today}\n"
                "---\n\n"
                f"# {ch['book_title']}\n"
            )
            md_path.write_text(header, encoding="utf-8")

        nailed_md = "\n".join(f"- {item}" for item in nailed) or "- No specific detail verified"
        missed_md = "\n".join(f"- {m.get('point', '')} *(p. {m.get('page', ch['start_page'])})*" for m in missed) or "- None flagged"
        echo_md = ""
        if echo:
            book_b_slug = _slugify(echo["book_title"])
            echo_md = f"- **Across your shelf:** [[{book_b_slug}#{echo['chapter_title']}]] — {echo['bridge_sentence']}\n"

        block = (
            f"\n## {ch['title']} (pp. {ch['start_page']}–{ch['end_page']}) — {today}\n"
            f"- **Recall depth:** {depth_score:.2f} / 4.0 · **Next review:** {next_review_date}\n"
            + (f"- **Takeaway:** {takeaway}\n" if takeaway else "")
            + echo_md
            + f"\n**Your explanation**\n> {transcript.strip()}\n"
            + f"\n**Nailed**\n{nailed_md}\n"
            + f"\n**Missed nuances**\n{missed_md}\n"
        )
        if ch["shelf"] == "fiction_narrative":
            lines = "".join(f"\n> {m['quote']} (p. {m['page']})\n" for m in missed if m.get("quote"))
            block = (
                f"\n## {ch['title']} (pp. {ch['start_page']}–{ch['end_page']}) — {today}\n"
                f"\n**What stayed with you**\n> {transcript.strip()}\n"
                + ("\n**Lines to revisit**\n" + lines if lines else "")
                + echo_md
            )
        with md_path.open("a", encoding="utf-8") as f:
            f.write(block)

        # Append one clean bidirectional backlink to Book B's note if it already exists
        if echo:
            book_b_slug = _slugify(echo["book_title"])
            book_b_path = self.memory_dir / f"{book_b_slug}.md"
            if book_b_path.is_file() and book_b_path != md_path:
                pair_link = f"[[{slug}#{ch['title']}]]"
                existing_b = book_b_path.read_text(encoding="utf-8")
                if pair_link not in existing_b:
                    prefix = "" if existing_b.endswith("\n") else "\n"
                    with book_b_path.open("a", encoding="utf-8") as fb:
                        fb.write(f"{prefix}- Linked from {pair_link} ({today})\n")

        return md_path

    def _get_other_book_chapters(self, current_book_id: str, limit: int = 150) -> list[dict[str, Any]]:
        """Gather up to `limit` chapters strictly from OTHER active digital/OCRed books."""
        with self._conn() as con:
            rows = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.id, c.book_id, c.idx, c.title, c.start_page, c.end_page, c.est_min,
                           c.snippet, b.title AS book_title, b.shelf
                    FROM chapters c
                    JOIN books b ON b.id = c.book_id
                    WHERE b.active = 1 AND b.id != ?
                      AND b.duplicate_of IS NULL
                      AND ((b.user_override = 'book') OR (b.user_override IS NULL AND b.is_book = 1))
                      AND NOT (b.needs_ocr = 1 AND b.ocr_done = 0)
                      AND (b.shelf != 'fiction_narrative' OR c.completed_at IS NOT NULL)
                    ORDER BY b.title ASC, c.idx ASC
                    """,
                    (current_book_id,),
                ).fetchall()
            ]
        if len(rows) <= limit:
            return rows
        by_book: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_book.setdefault(r["book_id"], []).append(r)
        pool: list[dict[str, Any]] = []
        round_idx = 0
        while len(pool) < limit:
            added = False
            for bid in sorted(by_book.keys()):
                lst = by_book[bid]
                if round_idx < len(lst):
                    pool.append(lst[round_idx])
                    added = True
                    if len(pool) >= limit:
                        break
            if not added:
                break
            round_idx += 1
        return pool

    def _offline_shelf_echo(
        self,
        ch: dict[str, Any],
        cleaned_recall: str,
        other_chapters: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Deterministic offline shelf echo: strictly silent unless a clear structural cross-book parallel matches."""
        if not other_chapters:
            return None
        recall_low = cleaned_recall.lower()
        rules: list[tuple[str, tuple[str, ...], tuple[str, ...], str]] = [
            (
                "isomorphic_law",
                ("goodhart", "proxy", "reward", "hacking", "penalty", "divergence", "unconstrained", "constraint", "kl"),
                ("unbounded", "backpressure", "queue", "little", "retry", "storm", "latency", "bound"),
                "Unbounded queues hide latency until collapse, just as an unconstrained proxy reward invites reward hacking.",
            ),
            (
                "shared_craft",
                ("scope", "70%", "plugin", "shipping", "abandon", "delay", "distraction", "cut-list", "avoid"),
                ("essential", "unnecessary", "tranquility", "distraction", "do less", "impediment", "putting off"),
                "Cutting invented scope echoes Marcus Aurelius’s rule that removing unnecessary actions restores clarity.",
            ),
        ]
        for bridge_kind, src_terms, dst_terms, bridge_sentence in rules:
            if sum(1 for t in src_terms if t in recall_low) < 2:
                continue
            best_cand: dict[str, Any] | None = None
            best_hits = 0
            best_ch_b: dict[str, Any] | None = None
            best_sent = ""
            best_pg = 1
            for cand in other_chapters:
                ch_b = self.get_chapter(cand["id"])
                if not ch_b or ch_b["book_id"] == ch["book_id"]:
                    continue
                hay = f"{ch_b['title']} {ch_b.get('snippet') or ''}".lower()
                if sum(1 for t in dst_terms if t in hay) == 0:
                    continue
                tagged_b = self.extract_chapter_text_tagged(ch_b, max_pages=6)
                blocks = re.split(r"\[Page\s+(\d+)\]\s*", tagged_b)
                for i in range(1, len(blocks) - 1, 2):
                    pg_no = int(blocks[i])
                    body = blocks[i + 1]
                    for sent in re.split(r"(?<=[.!?])\s+", body):
                        s = sent.strip()
                        if len(s) < 35:
                            continue
                        hits = sum(1 for t in dst_terms if t in s.lower())
                        if hits > best_hits:
                            best_hits = hits
                            best_cand = cand
                            best_ch_b = ch_b
                            best_sent = s
                            best_pg = pg_no
            if best_cand and best_ch_b and best_hits >= 2 and best_sent:
                gq, gp, grects, gfy = self._ground_quote_and_page(best_ch_b, best_sent, best_pg)
                if gq and grects:
                    return {
                        "book_id": best_ch_b["book_id"],
                        "book_title": best_ch_b["book_title"],
                        "cover_url": f"/api/books/{best_ch_b['book_id']}/cover",
                        "chapter_id": best_ch_b["id"],
                        "chapter_title": best_ch_b["title"],
                        "bridge_kind": bridge_kind,
                        "bridge_sentence": bridge_sentence,
                        "worth_citing": 0.78,
                        "quote": gq,
                        "page": gp,
                        "rects": grects,
                        "focus_y": gfy,
                    }
        return None

    async def evaluate_recall(
        self,
        chapter_id: str,
        transcript: str,
        input_mode: str = "text",
        sarvam: sv.SarvamClient | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> dict[str, Any]:
        import recall_verification as rv

        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        cleaned = transcript.strip()
        if len(cleaned) < 8:
            raise ValueError("Explain the chapter in at least one sentence before grading.")

        first, last = rv.resolve_recall_range(ch, start_page, end_page)
        ch["start_page"] = first
        ch["end_page"] = last

        tagged, page_texts, ocr_updates = await rv.build_recall_excerpt(ch, sarvam=sarvam, max_pages=10)
        if ocr_updates:
            merged_reflow = rv.merge_reflow_pages(ch.get("reflow_md") or "", ocr_updates)
            ch["reflow_md"] = merged_reflow
            with self._conn() as con:
                con.execute("UPDATE chapters SET reflow_md = ? WHERE id = ?", (merged_reflow, chapter_id))

        other_chapters = self._get_other_book_chapters(ch["book_id"], limit=150)
        echo: dict[str, Any] | None = None

        if sarvam:
            async def _safe_find_echo(http_client: httpx.AsyncClient) -> dict[str, Any] | None:
                if not other_chapters:
                    return None
                try:
                    return await sarvam.find_shelf_echo(
                        http_client, ch["book_title"], ch["title"], cleaned, other_chapters
                    )
                except Exception:
                    return None

            async with httpx.AsyncClient(timeout=60.0) as http:
                grade, delta, echo_hit = await asyncio.gather(
                    sarvam.grade_recall(http, tagged, cleaned),
                    sarvam.recall_delta(http, ch["book_title"], ch["title"], tagged, cleaned),
                    _safe_find_echo(http),
                )
                depth = grade["depth_score"]
                miscon = grade["has_misconception"]
                if depth >= 1.6 and not delta.get("nailed"):
                    try:  # A good note with no credit is a poor reply, so ask once more.
                        delta = await sarvam.recall_delta(http, ch["book_title"], ch["title"], tagged, cleaned)
                    except (httpx.HTTPError, sv.SarvamAPIError):
                        pass
                echo_craft_ms = 0
                if echo_hit and depth >= 1.0:
                    ch_b = self.get_chapter(echo_hit["chapter_id"])
                    if ch_b and ch_b["book_id"] != ch["book_id"]:
                        try:
                            book_b_tagged = self.extract_chapter_text_tagged(ch_b, max_pages=10)
                            crafted = await sarvam.craft_shelf_echo(
                                http,
                                ch["book_title"],
                                ch["title"],
                                cleaned,
                                ch_b["book_title"],
                                ch_b["title"],
                                book_b_tagged,
                                echo_hit["bridge_kind"],
                            )
                            echo_craft_ms = int(crafted.get("_elapsed_ms") or 0)
                            bridge_sentence = " ".join(str(crafted.get("bridge_sentence") or "").split()).strip('"“”')
                            bridge_sentence = bridge_sentence.replace("Book A", ch["book_title"]).replace("Book B", ch_b["book_title"])
                            raw_quote = str(crafted.get("quote") or "").strip()
                            try:
                                claimed_page = int(crafted.get("page") or ch_b["start_page"])
                            except (TypeError, ValueError):
                                claimed_page = int(ch_b["start_page"])
                            grounded_quote, grounded_page, rects, focus_y = self._ground_quote_and_page(
                                ch_b, raw_quote, claimed_page
                            )
                            # Second Hard Anti-Slop Gate (Rule 9): drop echo if Book B quote cannot be verified & highlighted
                            if bridge_sentence and grounded_quote and len(rects) > 0:
                                echo = {
                                    "book_id": ch_b["book_id"],
                                    "book_title": ch_b["book_title"],
                                    "cover_url": f"/api/books/{ch_b['book_id']}/cover",
                                    "chapter_id": ch_b["id"],
                                    "chapter_title": ch_b["title"],
                                    "bridge_kind": echo_hit["bridge_kind"],
                                    "bridge_sentence": bridge_sentence,
                                    "worth_citing": round(float(echo_hit["worth_citing"]), 3),
                                    "quote": grounded_quote,
                                    "page": grounded_page,
                                    "rects": rects,
                                    "focus_y": focus_y,
                                }
                        except Exception:
                            echo = None

            headline = str(delta.get("headline") or "").strip()
            nailed = [] if depth < 1.1 else [str(x).strip() for x in (delta.get("nailed") or []) if str(x).strip()][:6]
            nailed = rv.only_what_was_said(nailed, cleaned)
            if depth >= 1.6 and not miscon:
                nailed = rv.credit(nailed, cleaned, tagged)
            # A story headline may name only what the reader said.
            if nailed and (not headline or ch["shelf"] == "fiction_narrative"
                           and not rv.memory_words(headline) <= rv.memory_words(" ".join(nailed))):
                headline = "You remembered a lot of this." if len(nailed) > 2 else "You remembered this."
            if depth < 1.1 and headline.lower().startswith("you remembered"):
                headline = "That note missed this chapter’s main thread."
            elif depth >= 1.6 and any(
                k in headline.lower() for k in ("missed this chapter", "missed the chapter", "off-topic", "unrelated")
            ):
                headline = f"You remembered {nailed[0].rstrip('.').lower()}." if nailed else "You held onto the chapter’s core idea."
                if miscon:
                    headline = "Much of this is right. One detail is different on the page."
            raw_missed = (delta.get("missed") or [])[:2]
            missed = []
            for m in raw_missed:
                if not isinstance(m, dict):
                    continue
                try:
                    raw_pg = int(m.get("page") or ch["start_page"])
                except (TypeError, ValueError):
                    raw_pg = int(ch["start_page"])
                grounded_quote, grounded_pg, rects, focus_y = self._ground_quote_and_page(
                    ch, str(m.get("quote") or ""), raw_pg
                )
                if not grounded_quote:
                    continue
                asked = bool(m.get("answers_reader")) and bool(rv.forgotten_part(cleaned))
                if not asked and rv.already_recalled({"lead": m.get("lead"), "quote": grounded_quote}, cleaned, nailed):
                    continue
                missed.append(
                    {
                        "lead": str(m.get("lead") or "").strip(),
                        "point": str(m.get("point") or "").strip(),
                        "quote": grounded_quote,
                        "page": grounded_pg,
                        "rects": rects,
                        "focus_y": focus_y,
                        "asked": asked,
                    }
                )
            found = None if any(m["asked"] for m in missed) else rv.line_for_forgotten(cleaned, tagged)
            if found and delta.get("missed") is not None:
                quote, pg, rects, focus_y = self._ground_quote_and_page(ch, found[1], found[0])
                if quote and rects:
                    missed.insert(0, {"lead": "The part you forgot", "point": quote, "quote": quote, "page": pg,
                                      "rects": rects, "focus_y": focus_y, "asked": True})
                    del missed[2:]
            if miscon and not missed and headline.startswith("Much of this is right."):
                headline = "You remembered much of this."
            takeaway = str(delta.get("one_line_takeaway") or "").strip()
            if not headline:
                headline = (
                    "You held onto the chapter’s core idea."
                    if depth >= 2.2 and not miscon
                    else "Your reading note"
                )
            echo_prism_ms = int((sarvam.last_echo_telemetry or {}).get("elapsed_ms") or 0)
            timings = {
                "prism_ms": grade["elapsed_ms"],
                "llm_ms": delta.get("_elapsed_ms", 0),
                "echo_prism_ms": echo_prism_ms,
                "echo_craft_ms": echo_craft_ms,
            }
            mode = "live"
        else:
            off = rv.evaluate_recall_offline(ch, cleaned, tagged, page_texts, self._ground_quote_and_page)
            depth = off["depth_score"]
            miscon = off["has_misconception"]
            headline = off["headline"]
            nailed = off["nailed"]
            missed = off["missed"]
            if off["overlap"] >= 2:
                echo = self._offline_shelf_echo(ch, cleaned, other_chapters)
            takeaway = cleaned[:140]
            timings = {"prism_ms": 1, "llm_ms": 1, "echo_prism_ms": 1, "echo_craft_ms": 0}
            mode = "offline"
        # Never credit the reader with the very thing they said they forgot.
        if any(m.get("asked") for m in missed):
            headline = "One part slipped away."

        prev_days = int(ch.get("review_interval_days") or 0)
        next_days = compute_next_interval_days(depth, miscon, prev_days)
        now = dt.datetime.now(dt.timezone.utc)
        next_dt = now + dt.timedelta(days=next_days)
        next_date_str = next_dt.date().isoformat()
        md_path = self._export_recall_markdown(ch, cleaned, depth, nailed, missed, takeaway, next_date_str, echo=echo)

        with self._conn() as con:
            con.execute(
                """
                UPDATE chapters
                SET next_review_at = ?, review_interval_days = ?, last_recall_score = ?
                WHERE id = ?
                """,
                (next_dt.isoformat(), next_days, depth, chapter_id),
            )
            con.execute("UPDATE books SET last_opened_at = ? WHERE id = ?", (now.isoformat(), ch["book_id"]))
            con.execute(
                """
                INSERT INTO recalls (
                    book_id, chapter_id, created_at, transcript, input_mode,
                    depth_score, has_misconception, nailed_json, missed_json, takeaway, next_review_at, md_path, echo_json, start_page, end_page
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ch["book_id"],
                    chapter_id,
                    now.isoformat(),
                    cleaned,
                    input_mode,
                    depth,
                    1 if miscon else 0,
                    json.dumps(nailed),
                    json.dumps(missed),
                    takeaway,
                    next_dt.isoformat(),
                    str(md_path),
                    json.dumps(echo) if echo else "",
                    first,
                    last,
                ),
            )

        return {
            "chapter_id": chapter_id,
            "start_page": first,
            "end_page": last,
            "book_id": ch["book_id"],
            "depth_score": depth,
            "has_misconception": miscon,
            "headline": headline,
            "nailed": nailed,
            "missed": missed,
            "echo": echo,
            "takeaway": takeaway,
            "next_review_days": next_days,
            "next_review_date": next_date_str,
            "md_path": str(md_path),
            "timings": timings,
            "mode": mode,
        }

    def _transfer_context(self, chapter_id: str):
        import recall_verification as rv

        ch = self.get_chapter(chapter_id)
        if not ch:
            raise ValueError("Chapter not found.")
        with self._conn() as con:
            rec = con.execute(
                "SELECT * FROM recalls WHERE chapter_id = ? ORDER BY id DESC LIMIT 1", (chapter_id,)
            ).fetchone()
        missed = json.loads(rec["missed_json"]) if rec else []
        if not missed:
            return ch, rec, None, ""
        ch = rv.scope_chapter_to_recall(ch, rec)
        item = missed[0]
        source = self.extract_chapter_text_tagged(ch)
        if not item.get("rects"):
            if not (item.get("quote") and rv.quote_matches_tagged_page(source, item.get("page"), item["quote"])):
                item["quote"] = ""
        if item.get("quote"):
            item_page = item.get("page")
            if isinstance(item_page, int) and ch["start_page"] <= item_page <= ch["end_page"]:
                source = f"[Page {item_page}] {item['quote']}\n\n{source}"
            else:
                item["quote"] = ""
        return ch, rec, item, source

    async def build_transfer_challenge(self, chapter_id: str, sarvam: sv.SarvamClient | None = None) -> dict[str, Any]:
        ch, rec, item, source = self._transfer_context(chapter_id)
        if not item:
            return {"available": False}
        if sarvam:
            async with httpx.AsyncClient(timeout=60) as http:
                try:
                    task = await sarvam.generate_transfer_challenge(
                        http, ch["book_title"], ch["title"], item, rec["transcript"], source, max_attempts=3
                    )
                except TypeError:
                    # Compatible with unit-test stubs that omit optional max_attempts
                    task = await sarvam.generate_transfer_challenge(
                        http, ch["book_title"], ch["title"], item, rec["transcript"], source
                    )
        else:
            task = {
                "scenario": "A friend wants to use this idea at work. One assumption from the chapter no longer holds.",
                "question": "What would you change in their plan, and why?",
                "prior_note_summary": rec["transcript"][:160],
                "target_distinction": item["point"],
            }
        token = secrets.token_hex(16)
        prompt = task["scenario"] + " " + task["question"]
        with self._conn() as con:
            con.execute(
                "INSERT OR REPLACE INTO transfer_challenges VALUES (?, ?, ?, ?, ?)",
                (chapter_id, rec["id"], token, prompt, task["target_distinction"]),
            )
        # Rule 11: always show the reader's verbatim prior note (never an LLM paraphrase)
        verbatim_prior = " ".join((rec["transcript"] or "").split()).strip()
        if len(verbatim_prior) > 180:
            verbatim_prior = verbatim_prior[:177].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        return {"available": True, "token": token, "scenario": task["scenario"],
                "question": task["question"], "prior_note_summary": verbatim_prior}

    async def verify_transfer_challenge(
        self, chapter_id: str, challenge: dict[str, Any], answer_transcript: str,
        input_mode: str = "text", sarvam: sv.SarvamClient | None = None,
    ) -> dict[str, Any]:
        ch, rec, item, source = self._transfer_context(chapter_id)
        answer = answer_transcript.strip()
        if len(answer) < 8:
            raise ValueError("Explain your reasoning in a sentence.")
        with self._conn() as con:
            task = con.execute(
                "SELECT * FROM transfer_challenges WHERE chapter_id = ? AND token = ?",
                (chapter_id, str(challenge.get("token", ""))),
            ).fetchone()
        if not item or not task or task["recall_id"] != rec["id"]:
            raise ValueError("This check has expired. Open your latest note to try again.")

        passed = False
        grade = {}
        if sarvam:
            async with httpx.AsyncClient(timeout=60) as http:
                grade = await sarvam.grade_transfer_check(
                    http, source, rec["transcript"], task["target"], task["prompt"], answer
                )
                miscon = grade["misconception_prob"] >= 0.45
                passed = grade["causal_transfer"] >= 2.6 and grade["blindspot_closed"] >= 0.55 and not miscon
                reflection = await sarvam.transfer_reflection(
                    http, ch["book_title"], ch["title"], rec["transcript"], answer, task["target"], passed, source
                )
        else:
            reflection = {
                "headline": "Compare your reasoning with the passage",
                "then_summary": rec["transcript"], "now_summary": answer,
                "verdict_note": "Offline practice can’t verify your answer. Revisit this passage tomorrow.",
            }
        days = max(7, ch["review_interval_days"] * 3) if passed else 1
        now = dt.datetime.now(dt.timezone.utc)
        next_at = now + dt.timedelta(days=days)
        with self._conn() as con:
            deleted = con.execute(
                """DELETE FROM transfer_challenges WHERE chapter_id = ? AND token = ?
                   AND recall_id = (SELECT MAX(id) FROM recalls WHERE chapter_id = ?)""",
                (chapter_id, task["token"], chapter_id),
            )
            if not deleted.rowcount:
                raise ValueError("This check has expired. Open your latest note to try again.")
            con.execute(
                """UPDATE chapters SET next_review_at = ?, review_interval_days = ?,
                   last_recall_score = COALESCE(?, last_recall_score) WHERE id = ?""",
                (next_at.isoformat(), days, grade.get("causal_transfer"), chapter_id),
            )
            con.execute("UPDATE recalls SET next_review_at = ? WHERE id = ?", (next_at.isoformat(), rec["id"]))
            if passed:
                # source_page is kept only when its passage was verified on that page.
                con.execute(
                    """INSERT INTO verified_transfers
                       (recall_id, book_id, chapter_id, chapter_title, start_page, end_page, source_page,
                        question, answer, explanation, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (rec["id"], ch["book_id"], chapter_id, ch["title"], ch["start_page"], ch["end_page"],
                     item["page"] if item.get("quote") else None,
                     task["prompt"], answer, reflection["verdict_note"], now.isoformat()),
                )
                with Path(rec["md_path"]).open("a", encoding="utf-8") as f:
                    f.write(f"\n### Verified Transfer\n\n{task['prompt']}\n\n> {answer}\n\n"
                            f"{reflection['verdict_note']}\n\nNext review: {next_at.date()}\n")
        return {**reflection, **grade, "passed": passed, "chapter_id": chapter_id,
                "prior_transcript": rec["transcript"],
                "next_review_days": days, "missed": [item]}
