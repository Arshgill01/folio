"""Single-page & chapter-merged Document AI OCR cache, strict page mapping, and rescue language state."""
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import re
import sqlite3
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

import httpx
import pymupdf as fitz

import sarvam as sv

PLACEHOLDER_TEXT = "_Scanned page — configure SARVAM_API_KEY to reflow via Document AI._"
PLACEHOLDER_PREFIX = "_Scanned page"
DEFAULT_OCR_LANGUAGE = "en-IN"
MAX_REFLOW_SLICE_PAGES = 16

_STRIP_GLYPHS_RE = re.compile(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0b\x0c\x0e-\x1f]")
_PAGE_SECTION_RE = re.compile(r"(?m)^###\s+Page\s+(\d+)\s*$")
_ATX_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+(.+?)\s*$")
_HR_LINE_RE = re.compile(r"(?m)^\s*(?:[-*_]\s*){3,}\s*$")
_MD_IMG_LINE_RE = re.compile(r"(?m)^\s*!\[[^\]]*\]\([^)]*\)\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_SOFT_HYPHEN_WRAP_RE = re.compile(r"\u00ad[ \t]*\n[ \t]*")
_MULTI_PAGE_HR_SPLIT_RE = re.compile(r"\n{2,}---+\n{2,}")

_INFLIGHT_LOCKS: dict[tuple[int, str, int, str], asyncio.Lock] = {}


@asynccontextmanager
async def page_ocr_lock(book_id: str, page: int, language: str) -> AsyncIterator[None]:
    """Deduplicate concurrent in-flight OCR calls for the same (book_id, page, language) on an event loop."""
    key = (id(asyncio.get_running_loop()), book_id, int(page), language)
    lock = _INFLIGHT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _INFLIGHT_LOCKS[key] = lock
    await lock.acquire()
    try:
        yield
    finally:
        lock.release()
        if not lock.locked() and getattr(lock, "_waiters", None) in (None, ()):
            _INFLIGHT_LOCKS.pop(key, None)


def has_table(con: sqlite3.Connection, table_name: str) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def ensure_tables(con: sqlite3.Connection) -> None:
    """Create dedicated lazy OCR metadata and per-page cache tables without touching LibraryStore._init_db."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_ocr_books (
            book_id TEXT PRIMARY KEY,
            language TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_ocr_pages (
            book_id TEXT NOT NULL,
            page INTEGER NOT NULL,
            language TEXT NOT NULL,
            markdown TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (book_id, page)
        )
        """
    )


def fetch_chapter_row(con: sqlite3.Connection, chapter_id: str) -> sqlite3.Row | None:
    """Read chapter + book metadata + explicit rescue OCR language (if scan_ocr_books exists)."""
    if has_table(con, "scan_ocr_books"):
        return con.execute(
            """
            SELECT c.*, b.title AS book_title, b.author AS book_author, b.path AS book_path,
                   b.pages AS book_pages, b.shelf, b.cognitive_load, b.needs_ocr, b.ocr_done,
                   o.language AS ocr_language
            FROM chapters c
            JOIN books b ON b.id = c.book_id AND b.active = 1
            LEFT JOIN scan_ocr_books o ON o.book_id = b.id
            WHERE c.id = ?
            """,
            (chapter_id,),
        ).fetchone()
    return con.execute(
        """
        SELECT c.*, b.title AS book_title, b.author AS book_author, b.path AS book_path,
               b.pages AS book_pages, b.shelf, b.cognitive_load, b.needs_ocr, b.ocr_done,
               NULL AS ocr_language
        FROM chapters c
        JOIN books b ON b.id = c.book_id AND b.active = 1
        WHERE c.id = ?
        """,
        (chapter_id,),
    ).fetchone()


def resolve_ocr_language(chapter: dict[str, Any], explicit_language: str | None = None) -> str:
    if explicit_language and explicit_language in sv.LANGUAGE_BY_CODE:
        return explicit_language
    saved = chapter.get("ocr_language")
    if isinstance(saved, str) and saved in sv.LANGUAGE_BY_CODE:
        return saved
    return DEFAULT_OCR_LANGUAGE


def is_placeholder(text: str | None) -> bool:
    s = (text or "").strip()
    return not s or s.startswith(PLACEHOLDER_PREFIX)


def clean_ocr_page_markdown(raw: str) -> str:
    """Normalize one page of Document AI markdown into clean paragraphs safe for `### Page N` storage."""
    if not raw:
        return ""
    s = _STRIP_GLYPHS_RE.sub("", raw).replace("\r\n", "\n").replace("\r", "\n")
    s = _HTML_COMMENT_RE.sub("\n\n", s)
    s = _BR_TAG_RE.sub("\n", s)
    s = _SOFT_HYPHEN_WRAP_RE.sub("", s)
    s = _MD_IMG_LINE_RE.sub("\n\n", s)
    s = _HR_LINE_RE.sub("\n\n", s)
    # Put ATX headings on their own paragraph and strip leading `#` so `### Page N` delimiters stay unambiguous.
    s = _ATX_HEADING_RE.sub(r"\n\n\1\n\n", s)

    paras: list[str] = []
    for chunk in re.split(r"\n{2,}", s):
        one_line = " ".join(chunk.split()).strip()
        if not one_line or one_line.startswith(PLACEHOLDER_PREFIX):
            continue
        if re.fullmatch(r"[-*_]{3,}", one_line):
            continue
        paras.append(one_line)
    return "\n\n".join(paras)


def parse_valid_reflow_pages(reflow_md: str | None) -> dict[int, str]:
    """Parse `### Page N` sections while preserving multi-paragraph breaks and filtering placeholders."""
    md = (reflow_md or "").strip()
    if is_placeholder(md):
        return {}
    chunks = _PAGE_SECTION_RE.split(md)
    if len(chunks) < 3:
        return {}
    pages: dict[int, str] = {}
    for i in range(1, len(chunks) - 1, 2):
        pno = int(chunks[i])
        cleaned = clean_ocr_page_markdown(chunks[i + 1])
        if cleaned:
            pages[pno] = cleaned
    return pages


def format_reflow_pages(pages: dict[int, str], start_page: int | None = None, end_page: int | None = None) -> str:
    """Format `{page: markdown}` in ascending page order, strictly scoped to `[start_page, end_page]` when given."""
    blocks: list[str] = []
    for pno in sorted(pages):
        if start_page is not None and pno < start_page:
            continue
        if end_page is not None and pno > end_page:
            continue
        body = (pages[pno] or "").strip()
        if body and not is_placeholder(body):
            blocks.append(f"### Page {pno}\n\n{body}")
    return "\n\n".join(blocks)


def render_clean_page_display(
    stored_body: str,
    page: int,
    extract_page_fn: Callable[[str, int], str],
) -> str:
    """Render stored page markdown identically to `cached_ocr_blocks` / `_extract_page_from_reflow_md`."""
    clean = _STRIP_GLYPHS_RE.sub("", stored_body or "").strip()
    if is_placeholder(clean):
        return ""
    wrapped = f"### Page {page}\n\n{clean}"
    extracted = _STRIP_GLYPHS_RE.sub("", extract_page_fn(wrapped, page)).strip()
    if extracted and not is_placeholder(extracted):
        return extracted
    return clean


def read_cached_ocr_page(
    con: sqlite3.Connection,
    book_id: str,
    chapter_reflow_md: str | None,
    page: int,
    language: str,
    *,
    allow_any_language: bool = False,
) -> tuple[bool, str]:
    """Return `(found, stored_markdown)` for `(book_id, page)` in `language` (supporting verified blank pages)."""
    if has_table(con, "scan_ocr_pages"):
        row = con.execute(
            "SELECT language, markdown FROM scan_ocr_pages WHERE book_id = ? AND page = ?",
            (book_id, int(page)),
        ).fetchone()
        if row is not None:
            if not allow_any_language and str(row["language"]) != language:
                return (False, "")
            val = str(row["markdown"] or "")
            return (True, "" if is_placeholder(val) else val)

    ref_pages = parse_valid_reflow_pages(chapter_reflow_md)
    if int(page) in ref_pages:
        return (True, ref_pages[int(page)])
    return (False, "")


def load_book_ocr_pages(
    con: sqlite3.Connection,
    book_id: str,
    language: str,
    *,
    allow_any_language: bool = False,
) -> tuple[dict[int, str], set[int]]:
    """Return `(matching_pages, mismatched_lang_pages)` for `book_id` relative to `language`."""
    if not has_table(con, "scan_ocr_pages"):
        return {}, set()
    rows = con.execute(
        "SELECT page, language, markdown FROM scan_ocr_pages WHERE book_id = ?",
        (book_id,),
    ).fetchall()
    out: dict[int, str] = {}
    stale: set[int] = set()
    for r in rows:
        pno = int(r["page"])
        if not allow_any_language and str(r["language"]) != language:
            stale.add(pno)
            continue
        val = str(r["markdown"] or "")
        out[pno] = "" if is_placeholder(val) else clean_ocr_page_markdown(val)
    return out, stale


def sync_book_chapters_reflow(
    con: sqlite3.Connection,
    book_id: str,
    language: str,
    target_chapter_id: str | None = None,
) -> str:
    """Atomically merge cached OCR pages into each chapter's `reflow_md` strictly within `[start_page, end_page]`."""
    db_pages, stale_pages = load_book_ocr_pages(con, book_id, language)
    chapters = con.execute(
        "SELECT id, start_page, end_page, reflow_md FROM chapters WHERE book_id = ?",
        (book_id,),
    ).fetchall()
    target_md = ""
    for ch in chapters:
        cid = str(ch["id"])
        sp = int(ch["start_page"])
        ep = int(ch["end_page"])
        existing_raw = str(ch["reflow_md"] or "")
        merged = {
            p: body
            for p, body in parse_valid_reflow_pages(existing_raw).items()
            if sp <= p <= ep and p not in stale_pages
        }
        for p, body in db_pages.items():
            if sp <= p <= ep:
                if body:
                    merged[p] = body
                else:
                    merged.pop(p, None)
        new_md = format_reflow_pages(merged, sp, ep)
        # Clear persisted offline placeholders or write merged OCR pages without touching unrelated non-headed digital cache.
        should_update = (new_md != existing_raw) and (
            bool(new_md)
            or is_placeholder(existing_raw)
            or bool(_PAGE_SECTION_RE.search(existing_raw))
        )
        if should_update:
            con.execute("UPDATE chapters SET reflow_md = ? WHERE id = ?", (new_md, cid))
        final_md = new_md if should_update else existing_raw
        if cid == target_chapter_id:
            target_md = final_md
    return target_md


def persist_ocr_pages(
    con: sqlite3.Connection,
    book_id: str,
    language: str,
    page_map: dict[int, str],
    target_chapter_id: str | None = None,
) -> str:
    """Persist `{page: cleaned_markdown}` in `scan_ocr_pages` and merge into `chapters.reflow_md`."""
    ensure_tables(con)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    for pno, body in page_map.items():
        clean = "" if is_placeholder(body) else clean_ocr_page_markdown(body)
        con.execute(
            """
            INSERT OR REPLACE INTO scan_ocr_pages (book_id, page, language, markdown, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (book_id, int(pno), language, clean, now_iso),
        )
    return sync_book_chapters_reflow(con, book_id, language, target_chapter_id=target_chapter_id)


def record_book_language(con: sqlite3.Connection, book_id: str, language: str) -> None:
    """Persist explicit rescue language for `book_id` and purge any cached OCR from a different language."""
    ensure_tables(con)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    prev_row = con.execute(
        "SELECT language FROM scan_ocr_books WHERE book_id = ?",
        (book_id,),
    ).fetchone()
    prev_lang = str(prev_row["language"]) if prev_row is not None else None
    con.execute(
        """
        INSERT OR REPLACE INTO scan_ocr_books (book_id, language, updated_at)
        VALUES (?, ?, ?)
        """,
        (book_id, language, now_iso),
    )
    deleted = con.execute(
        "DELETE FROM scan_ocr_pages WHERE book_id = ? AND language != ?",
        (book_id, language),
    ).rowcount
    if (prev_lang is not None and prev_lang != language) or deleted > 0 or (
        prev_lang is None and language != DEFAULT_OCR_LANGUAGE
    ):
        con.execute("UPDATE chapters SET reflow_md = '' WHERE book_id = ?", (book_id,))
    sync_book_chapters_reflow(con, book_id, language)


def slice_pdf_pages(book_path: str, pages_1based: list[int]) -> bytes:
    """Extract an exact ordered subset of 1-based pages into a standalone in-memory PDF."""
    with fitz.open(book_path) as src:
        with fitz.open() as out:
            for p in pages_1based:
                out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
            return out.tobytes(deflate=True)


async def call_parse_pdf_slice(
    sarvam: sv.SarvamClient,
    http: httpx.AsyncClient,
    pdf_bytes: bytes,
    filename: str,
    language: str,
) -> dict[str, Any]:
    """Call `sarvam.parse_pdf_slice`, passing `language` whenever supported by the method signature."""
    fn = sarvam.parse_pdf_slice
    params = inspect.signature(fn).parameters
    accepts_lang = "language" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_lang:
        return await fn(http, pdf_bytes, filename, language=language)
    return await fn(http, pdf_bytes, filename)


def _parse_headed_markdown_strict(raw_md: str, requested_pages: list[int]) -> dict[int, str]:
    chunks = _PAGE_SECTION_RE.split(raw_md.strip())
    if len(chunks) < 3 or chunks[0].strip():
        raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
    allowed = set(requested_pages)
    seen: set[int] = set()
    mapped: dict[int, str] = {}
    for i in range(1, len(chunks) - 1, 2):
        pno = int(chunks[i])
        if pno not in allowed or pno in seen:
            raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
        seen.add(pno)
        mapped[pno] = clean_ocr_page_markdown(chunks[i + 1])
    return {p: mapped.get(p, "") for p in requested_pages}


def extract_strict_slice_pages(
    parsed: dict[str, Any],
    requested_pages: list[int],
) -> tuple[dict[int, str] | None, int]:
    """Map `sarvam.parse_pdf_slice` output (`{markdown, pages, elapsed_s}`) strictly to `requested_pages`.

    Returns `(mapped_pages, non_empty_count)`. When `len(requested_pages) > 1` and `sarvam.parse_pdf_slice`
    omitted blank pages (`0 < non_empty_count < len(requested_pages)`), returns `(None, non_empty_count)` so
    the caller can disambiguate per page rather than shifting later pages onto earlier page numbers.
    """
    if not isinstance(parsed, dict) or not requested_pages:
        raise sv.SarvamAPIError("Could not match scanned text to its original pages.")

    k = len(requested_pages)
    has_pages_list = isinstance(parsed.get("pages"), list)
    raw_pages: list[Any] = list(parsed["pages"]) if has_pages_list else []
    raw_md = str(parsed.get("markdown") or "")

    if k == 1:
        target = requested_pages[0]
        if has_pages_list and len(raw_pages) > 1:
            raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
        if has_pages_list and len(raw_pages) == 1:
            body_raw = str(raw_pages[0] or "")
            if _PAGE_SECTION_RE.search(body_raw):
                mapped = _parse_headed_markdown_strict(body_raw, requested_pages)
                return mapped, int(bool(mapped[target]))
            cleaned = clean_ocr_page_markdown(body_raw)
            return {target: cleaned}, int(bool(cleaned))
        if not raw_md.strip():
            return {target: ""}, 0
        if _PAGE_SECTION_RE.search(raw_md):
            mapped = _parse_headed_markdown_strict(raw_md, requested_pages)
            return mapped, int(bool(mapped[target]))
        segments = [seg for seg in _MULTI_PAGE_HR_SPLIT_RE.split(raw_md.strip()) if seg.strip()]
        if len(segments) > 1:
            raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
        cleaned = clean_ocr_page_markdown(raw_md)
        return {target: cleaned}, int(bool(cleaned))

    # Multi-page slice (k > 1)
    if has_pages_list and (len(raw_pages) > 0 or not raw_md.strip()):
        if len(raw_pages) > k:
            raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
        if len(raw_pages) == 0:
            return {p: "" for p in requested_pages}, 0
        if len(raw_pages) < k:
            return None, len(raw_pages)
        mapped = {p: clean_ocr_page_markdown(str(body or "")) for p, body in zip(requested_pages, raw_pages)}
        return mapped, sum(1 for v in mapped.values() if v)

    if not raw_md.strip():
        return {p: "" for p in requested_pages}, 0
    if _PAGE_SECTION_RE.search(raw_md):
        mapped = _parse_headed_markdown_strict(raw_md, requested_pages)
        return mapped, sum(1 for v in mapped.values() if v)
    segments = [seg for seg in _MULTI_PAGE_HR_SPLIT_RE.split(raw_md.strip()) if seg.strip()]
    if len(segments) > k:
        raise sv.SarvamAPIError("Could not match scanned text to its original pages.")
    if len(segments) < k:
        return None, len(segments)
    mapped = {p: clean_ocr_page_markdown(seg) for p, seg in zip(requested_pages, segments)}
    return mapped, sum(1 for v in mapped.values() if v)
