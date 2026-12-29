"""Fast in-book search (FTS5 passages + cached OCR + PDF/EPUB fallback) and page match locator."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections import OrderedDict
from pathlib import Path
from typing import Any

import pymupdf as fitz
from fastapi import APIRouter, HTTPException, Query

router = APIRouter()

_STRIP_GLYPHS_RE = re.compile(r"[\ufffd\ue000-\uf8ff]")
_SOFT_HYPHEN_RE = re.compile(r"\u00ad\n?")
_WRAP_HYPHEN_RE = re.compile(r"(?<=\w)-\n(?=\w)")
_PAGE_HEADING_RE = re.compile(r"(?m)^###\s+Page\s+(\d+)\s*$")
_LATIN_LIGATURES = str.maketrans({
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
})
_QUOTE_TRANSLATION = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2010": "-",
    "\u2011": "-",
})
_PHRASE_STOPWORDS = frozenset({
    "a", "an", "the", "to", "of", "in", "on", "at", "for", "by", "with", "is", "it", "be", "as", "or", "and",
})
_DIRTY_PASSAGES_SQL = (
    "SELECT rowid, page, body FROM passages WHERE book = ? AND ("
    "instr(body, char(64256)) > 0 OR instr(body, char(64257)) > 0 OR "
    "instr(body, char(64258)) > 0 OR instr(body, char(64259)) > 0 OR "
    "instr(body, char(64260)) > 0 OR instr(body, char(64261)) > 0 OR "
    "instr(body, char(64262)) > 0 OR instr(body, char(173)) > 0)"
)

# Bounded in-process fallback cache when a book cannot use SQLite FTS5 (e.g. FTS5 disabled).
_SCAN_CACHE: OrderedDict[tuple[str, int, int], list[tuple[int, str]]] = OrderedDict()
_SCAN_CACHE_MAX = 8


def _store():
    import app as app_mod

    return app_mod.get_store()


def _is_word_char(ch: str) -> bool:
    """True for Unicode letters, digits, combining marks (Indic matras/virama/pulli), and underscore."""
    return unicodedata.category(ch)[0] in ("L", "N", "M") or ch == "_"


def _normalize_ligatures(s: str) -> str:
    """Replace Latin presentation-form ligatures only (never NFKC-normalise Indic scripts)."""
    return s.translate(_LATIN_LIGATURES) if s else ""


def _clean_page_text(raw: str) -> str:
    if not raw:
        return ""
    s = unicodedata.normalize("NFC", raw)
    s = _normalize_ligatures(s)
    s = _SOFT_HYPHEN_RE.sub("", s)
    s = _WRAP_HYPHEN_RE.sub("", s)
    s = _STRIP_GLYPHS_RE.sub("", s)
    return " ".join(s.split())


def _fold_quotes(s: str) -> str:
    return s.translate(_QUOTE_TRANSLATION)


def _parse_query(raw: str) -> tuple[str, list[str], bool]:
    """Normalize query, detect explicit outer quotes, and return (clean_query, literal_words, phrase_only)."""
    q = _SOFT_HYPHEN_RE.sub("", _normalize_ligatures(unicodedata.normalize("NFC", raw or ""))).strip()[:200]
    if not q:
        return "", [], False
    phrase_only = False
    if len(q) >= 4 and (
        (q[0] == '"' and q[-1] == '"' and '"' not in q[1:-1])
        or (q[0] == "\u201c" and q[-1] == "\u201d" and "\u201c" not in q[1:-1] and "\u201d" not in q[1:-1])
    ):
        q = q[1:-1].strip()
        phrase_only = True
    words = [w for w in q.split() if w][:12]
    return q, words, phrase_only


def _fts_expr(words: list[str]) -> str:
    """Quote every literal word so FTS5 operators (AND/OR/NOT/NEAR/*/^/:/-/) are never executed."""
    quoted = []
    for w in words:
        if any(c.isalnum() for c in w):
            quoted.append('"' + w.replace('"', '""') + '"')
    return " ".join(quoted)


def _boundary_ok(text: str, start: int, end: int, matched: str) -> bool:
    if not matched:
        return False
    if _is_word_char(matched[0]) and start > 0 and _is_word_char(text[start - 1]):
        return False
    if _is_word_char(matched[-1]) and end < len(text) and _is_word_char(text[end]):
        return False
    return True


def _find_literal_spans(text: str, pattern: re.Pattern[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for m in pattern.finditer(text):
        s, e = m.start(), m.end()
        if _boundary_ok(text, s, e, m.group(0)):
            out.append((s, e))
    return out


def _compile_word_patterns(words: list[str]) -> tuple[re.Pattern[str] | None, list[re.Pattern[str]]]:
    folded_words = [_fold_quotes(w) for w in words]
    word_pats = [re.compile(re.escape(fw), re.IGNORECASE) for fw in folded_words]
    phrase_pat = (
        re.compile(r"\s+".join(re.escape(fw) for fw in folded_words), re.IGNORECASE)
        if len(folded_words) >= 2
        else None
    )
    return phrase_pat, word_pats


def _match_page(
    cleaned: str,
    phrase_pat: re.Pattern[str] | None,
    word_pats: list[re.Pattern[str]],
    phrase_only: bool,
) -> tuple[bool, list[tuple[int, int]], list[tuple[int, int]], list[list[tuple[int, int]]]]:
    """Verify exact literal words (including Indic combining marks) on a cleaned page string.

    Returns (matched, phrase_spans, all_spans, per_word_spans).
    """
    if not cleaned or not word_pats:
        return False, [], [], []
    folded = _fold_quotes(cleaned)
    phrase_spans = _find_literal_spans(folded, phrase_pat) if phrase_pat is not None else []
    if phrase_only and phrase_pat is not None:
        if not phrase_spans:
            return False, [], [], []
        return True, phrase_spans, phrase_spans, [phrase_spans]

    per_word: list[list[tuple[int, int]]] = []
    for pat in word_pats:
        spans = _find_literal_spans(folded, pat)
        if not spans:
            return False, [], [], []
        per_word.append(spans)

    if len(word_pats) == 1:
        return True, per_word[0], per_word[0], per_word

    all_spans = sorted(phrase_spans + [sp for group in per_word for sp in group])
    return True, phrase_spans, all_spans, per_word


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _best_focus_span(
    phrase_spans: list[tuple[int, int]],
    per_word: list[list[tuple[int, int]]],
) -> tuple[int, int]:
    """Choose the tightest span covering an exact phrase or all query words."""
    if phrase_spans:
        return phrase_spans[0]
    if len(per_word) == 1:
        return per_word[0][0]
    # Minimum-window cover over sorted occurrences of each unique word.
    events = sorted((sp[0], sp[1], wi) for wi, group in enumerate(per_word) for sp in group)
    need = len(per_word)
    counts: dict[int, int] = {}
    have = 0
    best: tuple[int, int] | None = None
    left = 0
    for right, (rs, re_, rwi) in enumerate(events):
        counts[rwi] = counts.get(rwi, 0) + 1
        if counts[rwi] == 1:
            have += 1
        while have == need and left <= right:
            ls, _, lwi = events[left]
            cand = (ls, re_)
            if best is None or (cand[1] - cand[0]) < (best[1] - best[0]):
                best = cand
            counts[lwi] -= 1
            if counts[lwi] == 0:
                have -= 1
            left += 1
    return best or per_word[0][0]


def _make_snippet(
    text: str,
    all_spans: list[tuple[int, int]],
    phrase_spans: list[tuple[int, int]],
    per_word: list[list[tuple[int, int]]],
    max_len: int = 168,
) -> tuple[str, list[dict[str, Any]]]:
    """Build a readable, sentence/word-aligned snippet and exact highlight segments."""
    n = len(text)
    f_start, f_end = _best_focus_span(phrase_spans, per_word)
    focus_len = f_end - f_start
    if focus_len > max_len - 24:
        # Very spread-out multi-word match: anchor cleanly on the first matched term.
        f_start, f_end = min(sp for group in per_word for sp in group)
        focus_len = f_end - f_start

    lead = min(64, max(28, (max_len - focus_len) // 2))
    trail = max(54, max_len - focus_len - lead)
    raw_start = max(0, f_start - lead)
    raw_end = min(n, f_end + trail)

    # Prefer starting right after a nearby sentence boundary when clean.
    win_start = raw_start
    if raw_start > 0:
        sent_match = None
        for m in re.finditer(r"[.!?।؟]\s+", text[raw_start:f_start]):
            sent_match = m
        if sent_match and (f_start - (raw_start + sent_match.end())) >= 10:
            win_start = raw_start + sent_match.end()
        else:
            # Snap forward past any partial word / combining-mark cluster.
            ws = raw_start
            while ws < f_start and _is_word_char(text[ws]):
                ws += 1
            while ws < f_start and text[ws].isspace():
                ws += 1
            if ws < f_start:
                win_start = ws

    # Prefer ending at a sentence end or clean word boundary.
    win_end = raw_end
    if raw_end < n:
        tail_slice = text[f_end:raw_end]
        sent_end = re.search(r"[.!?।؟](?=\s|$)", tail_slice)
        if sent_end and sent_end.end() >= 18:
            win_end = f_end + sent_end.end()
        else:
            we = raw_end
            while we > f_end and we < n and _is_word_char(text[we]):
                we -= 1
            while we > f_end and text[we - 1].isspace():
                we -= 1
            if we > f_end:
                win_end = we

    prefix = "…" if win_start > 0 else ""
    suffix = "…" if win_end < n else ""

    clipped = [
        (max(win_start, s) - win_start, min(win_end, e) - win_start)
        for s, e in _merge_spans(all_spans)
        if e > win_start and s < win_end
    ]
    segment = text[win_start:win_end]

    parts: list[dict[str, Any]] = []
    if prefix:
        parts.append({"t": prefix, "m": False})
    cursor = 0
    for s, e in clipped:
        if s > cursor:
            parts.append({"t": segment[cursor:s], "m": False})
        if e > s:
            parts.append({"t": segment[s:e], "m": True})
        cursor = max(cursor, e)
    if cursor < len(segment):
        parts.append({"t": segment[cursor:], "m": False})
    if suffix:
        if parts and not parts[-1]["m"]:
            parts[-1]["t"] += suffix
        else:
            parts.append({"t": suffix, "m": False})

    # Merge adjacent non-match segments (e.g. prefix + leading text) for tidy JSON.
    compact: list[dict[str, Any]] = []
    for part in parts:
        if not part["t"]:
            continue
        if compact and compact[-1]["m"] == part["m"]:
            compact[-1]["t"] += part["t"]
        else:
            compact.append(part)
    snippet = "".join(p["t"] for p in compact)
    return snippet, compact


def _parse_reflow_pages(reflow_md: str, fallback_page: int) -> dict[int, str]:
    """Extract {page_num: text} from cached chapter `reflow_md` (`### Page N` or whole-chapter OCR)."""
    if not reflow_md or not reflow_md.strip():
        return {}
    if reflow_md.strip().startswith("_Scanned page"):
        return {}
    chunks = _PAGE_HEADING_RE.split(reflow_md)
    pages: dict[int, str] = {}
    if len(chunks) >= 3:
        for i in range(1, len(chunks) - 1, 2):
            pno = int(chunks[i])
            body = chunks[i + 1].strip()
            if body:
                pages[pno] = body
    else:
        body = reflow_md.strip()
        if body:
            pages[fallback_page] = body
    return pages


def _cached_ocr_pages(con: sqlite3.Connection, book: dict[str, Any]) -> dict[int, str]:
    rows = con.execute(
        "SELECT start_page, reflow_md FROM chapters WHERE book_id = ? AND reflow_md != '' ORDER BY idx ASC",
        (book["id"],),
    ).fetchall()
    pages: dict[int, str] = {}
    for row in rows:
        for pno, txt in _parse_reflow_pages(row["reflow_md"] or "", int(row["start_page"])).items():
            if pno not in pages or len(txt) > len(pages[pno]):
                pages[pno] = txt
    # Rescued scans store pages 1..8 Document AI markdown in front_digest even before reflow.
    if book.get("needs_ocr") and book.get("ocr_done") and book.get("front_digest"):
        for pno, txt in _parse_reflow_pages(book["front_digest"], 1).items():
            if pno not in pages:
                pages[pno] = txt
    return pages


def _has_passages_table(con: sqlite3.Connection) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'passages' LIMIT 1"
    ).fetchone()
    return row is not None


def _extract_doc_pages(book_id: str, path: Path) -> list[tuple[int, str]]:
    """Read (1-based page, text) pairs from a PDF or EPUB via PyMuPDF with a bounded LRU cache."""
    try:
        st = path.stat()
    except OSError:
        return []
    key = (book_id, st.st_mtime_ns, st.st_size)
    if key in _SCAN_CACHE:
        _SCAN_CACHE.move_to_end(key)
        return _SCAN_CACHE[key]
    pages: list[tuple[int, str]] = []
    try:
        with fitz.open(path) as doc:
            for page in doc:
                raw = page.get_text("text")
                body = _WRAP_HYPHEN_RE.sub("", _SOFT_HYPHEN_RE.sub("", _normalize_ligatures(raw)))
                pages.append((page.number + 1, body))
    except Exception:
        return []
    _SCAN_CACHE[key] = pages
    if len(_SCAN_CACHE) > _SCAN_CACHE_MAX:
        _SCAN_CACHE.popitem(last=False)
    return pages


def _repair_cached_passages(con: sqlite3.Connection, book_id: str) -> list[tuple[int, str]]:
    """Normalize already-cached FTS5 rows containing Latin ligatures or soft hyphens.

    Updates the index in place when writable; if updating fails, returns normalized rows so
    the caller can still include them in search candidates.
    """
    try:
        dirty = con.execute(_DIRTY_PASSAGES_SQL, (book_id,)).fetchall()
    except sqlite3.OperationalError:
        return []
    if not dirty:
        return []
    normalized = [
        (
            r["rowid"],
            int(r["page"]),
            _WRAP_HYPHEN_RE.sub("", _SOFT_HYPHEN_RE.sub("", _normalize_ligatures(r["body"] or ""))),
        )
        for r in dirty
    ]
    try:
        con.executemany(
            "UPDATE passages SET body = ? WHERE rowid = ?",
            [(body, rid) for rid, _, body in normalized],
        )
        return []
    except sqlite3.OperationalError:
        return [(pno, body) for _, pno, body in normalized]


def _backfill_passages(con: sqlite3.Connection, book: dict[str, Any]) -> bool:
    """Lazily populate FTS5 passages once for older unindexed or restored digital PDF/EPUB books."""
    path = Path(book["path"])
    if not path.is_file():
        return False
    pages = _extract_doc_pages(book["id"], path)
    if not pages:
        return False
    # Re-check inside the write transaction so concurrent searches never double-insert.
    if con.execute("SELECT 1 FROM passages WHERE book = ? LIMIT 1", (book["id"],)).fetchone():
        return True
    try:
        con.executemany(
            "INSERT INTO passages(book, page, body) VALUES(?, ?, ?)",
            [(book["id"], pno, body) for pno, body in pages],
        )
        return True
    except sqlite3.OperationalError:
        return False


def _chapter_for_page(chapters: list[dict[str, Any]], page: int) -> tuple[dict[str, Any] | None, bool]:
    for ch in chapters:
        if int(ch["start_page"]) <= page <= int(ch["end_page"]):
            return ch, True
    if chapters:
        # Front-matter or trailing unchaptered page: attach to nearest boundary chapter.
        if page < int(chapters[0]["start_page"]):
            return chapters[0], False
        return chapters[-1], False
    return None, False


def search_book(
    store: Any,
    book_id: str,
    query: str,
    limit: int = 40,
) -> dict[str, Any]:
    """Search exact literal words anywhere in one book using FTS5 + OCR/file fallback."""
    book = store.get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found.")

    clean_q, words, phrase_only = _parse_query(query)
    needs_ocr = bool(book.get("needs_ocr"))
    # No spoilers until the reader actually searches (at least 2 chars).
    if len(clean_q) < 2 or not words:
        return {
            "book_id": book_id,
            "query": clean_q,
            "terms": [],
            "phrase_only": phrase_only,
            "total": 0,
            "truncated": False,
            "source": "idle",
            "needs_ocr": needs_ocr,
            "hits": [],
        }

    phrase_pat, word_pats = _compile_word_patterns(words)
    fts = _fts_expr(words)
    candidates: dict[int, str] = {}
    source = "fts5"

    with store._conn() as con:
        ocr_pages = _cached_ocr_pages(con, book)
        has_fts = _has_passages_table(con)
        indexed = bool(
            has_fts and con.execute("SELECT 1 FROM passages WHERE book = ? LIMIT 1", (book_id,)).fetchone()
        )
        if has_fts and not indexed and not needs_ocr:
            indexed = _backfill_passages(con, book)

        if indexed:
            fallback_dirty = _repair_cached_passages(con, book_id)
            for pno, body in fallback_dirty:
                if pno not in candidates:
                    candidates[pno] = body

        if indexed and fts:
            try:
                rows = con.execute(
                    "SELECT page, body FROM passages WHERE book = ? AND passages MATCH ? ORDER BY rank LIMIT 500",
                    (book_id, fts),
                ).fetchall()
                for row in rows:
                    pno = int(row["page"])
                    if pno not in candidates:
                        candidates[pno] = row["body"] or ""
                source = "fts5+ocr" if ocr_pages else "fts5"
            except sqlite3.OperationalError:
                indexed = False

        # Merge cached OCR pages (covers scanned books and hybrid OCR chapters).
        for pno, body in ocr_pages.items():
            if pno not in candidates or len(body) > len(candidates[pno]):
                candidates[pno] = body

        # Performant fallback when FTS5 isn't usable (no FTS5 build, punctuation-only query, or unindexed).
        if not indexed or not fts:
            if not needs_ocr:
                disk_pages = _extract_doc_pages(book_id, Path(book["path"]))
                for pno, body in disk_pages:
                    if pno not in candidates:
                        candidates[pno] = body
                source = "scan+ocr" if (disk_pages and ocr_pages) else ("scan" if disk_pages else ("ocr" if ocr_pages else "unsearchable"))
            else:
                source = "ocr" if ocr_pages else "unsearchable"

    chapters = book.get("chapters") or []
    hits: list[dict[str, Any]] = []
    for pno, raw_body in candidates.items():
        cleaned = _clean_page_text(raw_body)
        ok, phrase_spans, all_spans, per_word = _match_page(cleaned, phrase_pat, word_pats, phrase_only)
        if not ok:
            continue
        if len(words) > 1 and phrase_spans:
            hl_spans = phrase_spans
        elif len(words) >= 3:
            content_spans = [
                sp
                for w, grp in zip(words, per_word)
                if w.casefold() not in _PHRASE_STOPWORDS
                for sp in grp
            ]
            hl_spans = sorted(content_spans) if content_spans else all_spans
        else:
            hl_spans = all_spans
        snippet, parts = _make_snippet(cleaned, hl_spans, phrase_spans, per_word)
        ch, in_chapter = _chapter_for_page(chapters, pno)
        match_count = (
            len(phrase_spans)
            if (len(words) > 1 and phrase_spans)
            else (min(len(g) for g in per_word) if len(words) > 1 else len(all_spans))
        )
        hits.append(
            {
                "page": pno,
                "chapter_id": ch["id"] if ch else None,
                "chapter_idx": int(ch["idx"]) if (ch and in_chapter) else 0,
                "chapter_title": ch["title"] if (ch and in_chapter) else "Front matter",
                "in_chapter": in_chapter,
                "count": match_count,
                "phrase_match": bool(phrase_spans),
                "snippet": snippet,
                "parts": parts,
            }
        )

    # For 3+ word phrases, if exact phrase matches exist, omit noisy scattered pages.
    if len(words) >= 3 and any(h["phrase_match"] for h in hits):
        hits = [h for h in hits if h["phrase_match"]]

    # Exact-phrase matches first, then chronological reading order across the book.
    hits.sort(key=lambda h: (0 if h["phrase_match"] else 1, h["page"]))
    total = len(hits)
    truncated = total > limit
    return {
        "book_id": book_id,
        "query": clean_q,
        "terms": words,
        "phrase_only": phrase_only,
        "total": total,
        "truncated": truncated,
        "source": source,
        "needs_ocr": needs_ocr,
        "hits": hits[:limit],
    }


def _merge_line_rects(rects: list[dict[str, float]]) -> list[dict[str, float]]:
    """Coalesce adjacent match boxes on the same line into sleek overlay bands."""
    if not rects:
        return []
    ordered = sorted(rects, key=lambda r: (round(r["y"], 1), r["x"]))
    merged = [dict(ordered[0])]
    for r in ordered[1:]:
        prev = merged[-1]
        same_line = abs(r["y"] - prev["y"]) <= max(1.2, prev["h"] * 0.6)
        close_x = r["x"] <= (prev["x"] + prev["w"] + 2.2)
        if same_line and close_x:
            x0 = min(prev["x"], r["x"])
            y0 = min(prev["y"], r["y"])
            x1 = max(prev["x"] + prev["w"], r["x"] + r["w"])
            y1 = max(prev["y"] + prev["h"], r["y"] + r["h"])
            prev.update(x=round(x0, 2), y=round(y0, 2), w=round(x1 - x0, 2), h=round(y1 - y0, 2))
        else:
            merged.append(dict(r))
    return merged


# Handlers are async so every MuPDF call stays on the event loop thread: MuPDF is not thread-safe.
@router.get("/api/books/{book_id}/find")
async def find_in_book(
    book_id: str,
    q: str = Query(default=""),
    limit: int = Query(default=40, ge=1, le=100),
) -> dict[str, Any]:
    return search_book(_store(), book_id, q, limit=limit)


@router.get("/api/books/{book_id}/locate")
async def locate_on_page(
    book_id: str,
    page: int = Query(..., ge=1),
    q: str = Query(default=""),
) -> dict[str, Any]:
    """Return normalized `%` overlay rects on one PDF/EPUB page for non-body hits (headings, code, etc.)."""
    store = _store()
    book = store.get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found.")
    clean_q, words, phrase_only = _parse_query(q)
    if len(clean_q) < 2 or not words or book.get("needs_ocr"):
        return {"page": page, "rects": []}
    path = Path(book["path"])
    if not path.is_file():
        return {"page": page, "rects": []}

    phrase_pat, word_pats = _compile_word_patterns(words)
    needles = [clean_q] if len(words) > 1 else []
    if not phrase_only or len(words) == 1:
        needles.extend(words[:6])
    raw_rects: list[dict[str, float]] = []

    def _to_pct_rect(x0: float, y0: float, x1: float, y1: float, pw: float, ph: float) -> dict[str, float]:
        x = max(0.0, min(100.0, (x0 / pw) * 100.0))
        y = max(0.0, min(100.0, (y0 / ph) * 100.0))
        w = max(0.5, min(100.0 - x, ((x1 - x0) / pw) * 100.0))
        h = max(0.8, min(100.0 - y, ((y1 - y0) / ph) * 100.0))
        return {"x": round(x, 2), "y": round(y, 2), "w": round(w, 2), "h": round(h, 2)}

    try:
        with fitz.open(path) as doc:
            if page > len(doc):
                return {"page": page, "rects": []}
            pg = doc[page - 1]
            pw = float(pg.rect.width) or 1.0
            ph = float(pg.rect.height) or 1.0
            pg_words = pg.get_text("words")
            norm_words = [
                _fold_quotes(_normalize_ligatures(unicodedata.normalize("NFC", w_entry[4]).replace("\u00ad", "")))
                for w_entry in pg_words
            ]

            # For multi-word queries, prefer exact contiguous phrase rects so stray words are never marked.
            if phrase_pat is not None and norm_words:
                joined_parts: list[str] = []
                word_char_ranges: list[tuple[int, int, int]] = []
                pos = 0
                for wi, nw in enumerate(norm_words):
                    if not nw:
                        continue
                    if joined_parts:
                        joined_parts.append(" ")
                        pos += 1
                    s_pos = pos
                    joined_parts.append(nw)
                    pos += len(nw)
                    word_char_ranges.append((s_pos, pos, wi))
                joined_page = "".join(joined_parts)
                phrase_spans = _find_literal_spans(joined_page, phrase_pat)
                if phrase_spans:
                    matched_indices: set[int] = set()
                    for ps, pe in phrase_spans:
                        for ws, we, wi in word_char_ranges:
                            if we > ps and ws < pe:
                                matched_indices.add(wi)
                    for wi in sorted(matched_indices):
                        x0, y0, x1, y1, *_ = pg_words[wi]
                        raw_rects.append(_to_pct_rect(x0, y0, x1, y1, pw, ph))

            if not raw_rects and (not phrase_only or len(words) == 1):
                active_pats = word_pats[:6]
                if len(words) >= 3:
                    non_stop = [pat for w, pat in zip(words, word_pats) if w.casefold() not in _PHRASE_STOPWORDS]
                    if non_stop:
                        active_pats = non_stop[:6]
                for w_entry, folded in zip(pg_words, norm_words):
                    if any(_find_literal_spans(folded, pat) for pat in active_pats):
                        x0, y0, x1, y1, *_ = w_entry
                        raw_rects.append(_to_pct_rect(x0, y0, x1, y1, pw, ph))

            if not raw_rects:
                for needle in needles:
                    found = pg.search_for(needle)
                    for rc in found[:24]:
                        raw_rects.append(_to_pct_rect(rc.x0, rc.y0, rc.x1, rc.y1, pw, ph))
                    if raw_rects and needle == clean_q:
                        break
    except Exception:
        return {"page": page, "rects": []}

    return {"page": page, "rects": _merge_line_rects(raw_rects)[:24]}
