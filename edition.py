"""Highlights, marginalia and the personal reading edition (PDF + Markdown)."""
from __future__ import annotations

import colorsys
import datetime as dt
import html
import io
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote as url_quote

import pymupdf as fitz
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, BeforeValidator, Field

import library as lib_mod

router = APIRouter()

Color = Literal["honey", "sage", "rose", "sky"]
SWASH = {"honey": "#f9e3a0", "sage": "#d3e4c8", "rose": "#f6d3cb", "sky": "#cde1ec"}


def _well_formed(value: Any) -> Any:
    # A truncated emoji arrives as a lone surrogate, which SQLite and JSON cannot store.
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return value


Text = Annotated[str, BeforeValidator(_well_formed)]


class AnnotationRequest(BaseModel):
    chapter_id: Text
    page: int = Field(ge=1)
    block_idx: int = Field(ge=0)
    start_offset: int = Field(ge=0)
    end_offset: int = Field(ge=1)
    quote: Text
    note: Text = Field(default="", max_length=4000)
    color: Color = "honey"


class AnnotationUpdate(BaseModel):
    note: Text | None = Field(default=None, max_length=4000)
    color: Color | None = None


def _store() -> lib_mod.LibraryStore:
    from app import get_store

    return get_store()


def _conn(store: lib_mod.LibraryStore):
    con = store._conn()
    con.execute(
        """CREATE TABLE IF NOT EXISTS annotations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT NOT NULL,
            chapter_id TEXT NOT NULL,
            page INTEGER NOT NULL,
            block_idx INTEGER NOT NULL,
            start_offset INTEGER NOT NULL,
            end_offset INTEGER NOT NULL,
            quote TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT 'honey',
            created_at TEXT NOT NULL
        )"""
    )
    return con


def _public(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in row.keys() if k != "book_id"}


def _book(store: lib_mod.LibraryStore, book_id: str) -> dict[str, Any]:
    book = store.get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found.")
    return book


def list_annotations(store: lib_mod.LibraryStore, book_id: str) -> list[dict[str, Any]]:
    with _conn(store) as con:
        rows = con.execute(
            "SELECT * FROM annotations WHERE book_id = ? ORDER BY page, block_idx, start_offset, id", (book_id,)
        ).fetchall()
    return [_public(r) for r in rows]


# Handlers are async so every MuPDF call stays on the event loop thread: MuPDF is not thread-safe.
@router.get("/api/books/{book_id}/annotations")
async def get_annotations(book_id: str) -> dict[str, Any]:
    store = _store()
    _book(store, book_id)
    return {"annotations": list_annotations(store, book_id)}


@router.post("/api/books/{book_id}/annotations")
async def add_annotation(book_id: str, req: AnnotationRequest) -> dict[str, Any]:
    store = _store()
    book = _book(store, book_id)
    ch = next((c for c in book["chapters"] if c["id"] == req.chapter_id), None)
    if not ch:
        raise HTTPException(status_code=404, detail="Chapter not found in this book.")
    if not ch["start_page"] <= req.page <= ch["end_page"]:
        raise HTTPException(status_code=400, detail="Page outside this chapter.")
    try:
        with fitz.open(book["path"]) as doc:
            blocks = lib_mod._extract_page_elements(doc[req.page - 1])[0] if req.page <= len(doc) else []
    except (fitz.FileNotFoundError, fitz.FileDataError) as exc:
        raise HTTPException(status_code=404, detail="The original PDF is no longer available.") from exc
    if not blocks:
        blocks = lib_mod.cached_ocr_blocks(ch, req.page)
    if req.block_idx >= len(blocks):
        raise HTTPException(status_code=400, detail="Paragraph not found.")
    text = blocks[req.block_idx]["text"]
    if not (
        req.start_offset < req.end_offset <= len(text)
        and req.quote.strip()
        and text[req.start_offset : req.end_offset] == req.quote
    ):
        raise HTTPException(status_code=400, detail="The highlight does not match the text on this page.")
    with _conn(store) as con:
        cur = con.execute(
            """INSERT INTO annotations
               (book_id, chapter_id, page, block_idx, start_offset, end_offset, quote, note, color, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (book_id, req.chapter_id, req.page, req.block_idx, req.start_offset, req.end_offset, req.quote,
             req.note.strip(), req.color, dt.datetime.now(dt.timezone.utc).isoformat()),
        )
        return _public(con.execute("SELECT * FROM annotations WHERE id = ?", (cur.lastrowid,)).fetchone())


@router.put("/api/books/{book_id}/annotations/{annotation_id}")
async def update_annotation(book_id: str, annotation_id: int, req: AnnotationUpdate) -> dict[str, Any]:
    store = _store()
    _book(store, book_id)
    note = None if req.note is None else req.note.strip()
    with _conn(store) as con:
        con.execute(
            "UPDATE annotations SET note = COALESCE(?, note), color = COALESCE(?, color) WHERE id = ? AND book_id = ?",
            (note, req.color, annotation_id, book_id),
        )
        row = con.execute(
            "SELECT * FROM annotations WHERE id = ? AND book_id = ?", (annotation_id, book_id)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Highlight not found.")
    return _public(row)


@router.delete("/api/books/{book_id}/annotations/{annotation_id}")
async def delete_annotation(book_id: str, annotation_id: int) -> dict[str, Any]:
    store = _store()
    _book(store, book_id)
    with _conn(store) as con:
        cur = con.execute("DELETE FROM annotations WHERE id = ? AND book_id = ?", (annotation_id, book_id))
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="Highlight not found.")
    return {"deleted": annotation_id}


# ---------------------------------------------------------------- gathering


def _date(iso: str) -> str:
    when = dt.datetime.fromisoformat(iso).astimezone()
    return f"{when.day} {when:%B %Y}"


def _pages(first: int, last: int) -> str:
    return f"p. {first}" if first == last else f"pp. {first}–{last}"


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _progress(ch: dict[str, Any]) -> str:
    if ch["completed_at"]:
        return f"Marked finished {_date(ch['completed_at'])}"
    if ch["last_read_page"]:
        return f"Place kept at p. {ch['last_read_page']}"
    return "No place kept yet"


def _checked_quote(store: lib_mod.LibraryStore, chapter: dict[str, Any], rec: Any, item: dict[str, Any]) -> str:
    """Return the stored source line only when it was located on, or still matches, its cited page."""
    import recall_verification as rv

    quote = str(item.get("quote") or "").strip()
    if not quote or item.get("rects"):
        return quote
    full = store.get_chapter(chapter["id"])
    try:
        tagged = store.extract_chapter_text_tagged(rv.scope_chapter_to_recall(full, rec))
    except fitz.FileNotFoundError:
        return ""
    return quote if rv.quote_matches_tagged_page(tagged, item.get("page"), quote) else ""


def _reflection(store: lib_mod.LibraryStore, book: dict[str, Any], chapter: dict[str, Any] | None, rec: Any) -> dict[str, Any]:
    fiction = book["shelf"] == "fiction_narrative"
    revisit, corrected = [], []
    for item in json.loads(rec["missed_json"] or "[]"):
        quote = _checked_quote(store, chapter, rec, item) if chapter else ""
        point = str(item.get("point") or "").strip()
        # Offline notes repeat the passage as the point; that is a passage to check, not a correction.
        if fiction or _same(point, quote):
            point = ""
        if not (quote or point):
            continue
        entry = {"point": point, "quote": quote, "page": item.get("page")}
        (corrected if rec["has_misconception"] and point and quote else revisit).append(entry)
    try:
        echo = json.loads(rec["echo_json"] or "null")
    except ValueError:
        echo = None
    first = rec["start_page"] or (chapter["start_page"] if chapter else None)
    last = rec["end_page"] or (chapter["end_page"] if chapter else None)
    return {
        "kind": {"voice": "Spoken reflection", "text": "Typed reflection"}.get(rec["input_mode"], "Reflection"),
        "date": _date(rec["created_at"]),
        "pages": _pages(first, last) if first and last else "",
        "text": rec["transcript"].strip(),
        "held": [] if fiction else [str(x).strip() for x in json.loads(rec["nailed_json"] or "[]") if str(x).strip()],
        "corrected": corrected,
        "revisit": revisit,
        "revisit_label": "Lines to revisit" if fiction else "Worth another look",
        "echo": echo if echo and echo.get("bridge_sentence") and echo.get("quote") else None,
    }


_TRANSFER_RE = re.compile(
    r"^### Verified Transfer\n\n(.+?)\n\n> (.+?)\n\n([^\n]+)\n\nNext review: \d{4}-\d\d-\d\d$", re.M | re.S
)


def _legacy_transfers(con: Any, book_id: str, saved: list[Any]) -> list[dict[str, Any]]:
    """Checks passed before verified_transfers existed live only in the Markdown note, which names no chapter."""
    recalls = con.execute("SELECT md_path, transcript, takeaway FROM recalls WHERE book_id = ? ORDER BY id", (book_id,)).fetchall()
    found = []
    for path in dict.fromkeys(r["md_path"] for r in recalls if r["md_path"]):
        # Books whose titles share a slug share one note, so its transfers cannot be attributed.
        if con.execute("SELECT 1 FROM recalls WHERE md_path = ? AND book_id != ?", (path, book_id)).fetchone():
            continue
        if not Path(path).is_file():
            continue
        note = Path(path).read_text(encoding="utf-8", errors="replace")
        # A reflection that merely contains this heading is not a verified transfer.
        for r in recalls:
            for prefix, own in (("**Takeaway:** ", r["takeaway"] or ""), ("> ", r["transcript"])):
                if "###" in own:
                    note = note.replace(prefix + own.replace("\r\n", "\n") + "\n", "", 1)
        # Newer checks are appended to the note too. Drop them whole, whatever their answers contain.
        for t in saved:
            block = f"### Verified Transfer\n\n{t['question']}\n\n> {t['answer']}\n\n{t['explanation']}\n"
            note = note.replace(block.replace("\r\n", "\n"), "", 1)
        found += [
            {"prompt": p.strip(), "answer": a.strip(), "verdict": v.strip(), "source": "", "date": ""}
            for p, a, v in _TRANSFER_RE.findall(note)
            # The reader may have edited a newer check's explanation in the note.
            if not any(_same(p, t["question"]) and _same(a, t["answer"]) for t in saved)
        ]
    return found


def _verified_transfers(con: Any, book_id: str) -> tuple[list[dict[str, Any]], list[Any]]:
    """Passed transfer checks, oldest first, and the stored rows behind the ones with known provenance."""
    saved = con.execute("SELECT * FROM verified_transfers WHERE book_id = ? ORDER BY id", (book_id,)).fetchall()
    return _legacy_transfers(con, book_id, saved) + [
        {
            "prompt": t["question"], "answer": t["answer"], "verdict": t["explanation"], "date": _date(t["created_at"]),
            "source": f"{t['chapter_title']}, "
            + (f"p. {t['source_page']}" if t["source_page"] else _pages(t["start_page"], t["end_page"])),
        }
        for t in saved
    ], saved


def _carried_questions(con: Any, book: dict[str, Any]) -> list[dict[str, Any]]:
    """Every question answered on a return visit, then the one still waiting. The tables appear on first use."""
    tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE name LIKE 'tomorrow_%'")}
    found = []
    if "tomorrow_answers" in tables:
        found += con.execute("SELECT * FROM tomorrow_answers WHERE book_id = ? ORDER BY id", (book["id"],)).fetchall()
    if "tomorrow_bookmarks" in tables:
        now = con.execute("SELECT * FROM tomorrow_bookmarks WHERE book_id = ?", (book["id"],)).fetchone()
        if now and not any(r["question"] == now["question"] and r["chapter_id"] == now["chapter_id"] for r in found):
            found.append(now)
    titles = {c["id"]: c["title"] for c in book["chapters"]}
    carried = []
    for row in found:
        chapter, answer = titles.get(row["chapter_id"], "Other pages"), row["answer"].strip()
        carried.append({
            "label": "Your question" if row["origin"] == "user" else "A question Folio suggested",
            "question": row["question"],
            "answer": answer,
            "forgot": answer == FORGOT,
            "quote": row["quote"] if answer == FORGOT else "",
            "chapter": chapter,
            "page": row["source_page"],
            "source": f"{chapter}, p. {row['source_page']}",
            "date": _date(row["answered_at"] or row["created_at"]),
        })
    return carried


def collect_edition(store: lib_mod.LibraryStore, book_id: str) -> dict[str, Any]:
    book = _book(store, book_id)
    highlights = list_annotations(store, book_id)
    with store._conn() as con:
        recalls = con.execute("SELECT * FROM recalls WHERE book_id = ? ORDER BY id", (book_id,)).fetchall()
        inbound = con.execute(
            """SELECT r.echo_json, r.created_at, b.title AS book_title, c.title AS chapter_title
               FROM recalls r JOIN books b ON b.id = r.book_id AND b.active = 1
               LEFT JOIN chapters c ON c.id = r.chapter_id
               WHERE r.book_id != ? AND r.echo_json LIKE ? ORDER BY r.id""",
            (book_id, f"%{book_id}%"),
        ).fetchall()
        transfers, proven = _verified_transfers(con, book_id)
        carried = _carried_questions(con, book)

    by_id = {c["id"]: c for c in book["chapters"]}
    sections = [{"chapter": c, "highlights": [], "reflections": []} for c in book["chapters"]]
    loose = {"chapter": None, "highlights": [], "reflections": []}
    slots = {s["chapter"]["id"]: s for s in sections}
    for h in highlights:
        # A rescan may rebuild chapters; the page still says where the line belongs.
        slot = slots.get(h["chapter_id"]) or next(
            (s for s in sections if s["chapter"]["start_page"] <= h["page"] <= s["chapter"]["end_page"]), loose
        )
        slot["highlights"].append(h)
    for rec in recalls:
        slots.get(rec["chapter_id"], loose)["reflections"].append(
            _reflection(store, book, by_id.get(rec["chapter_id"]), rec)
        )

    from_shelf = []
    for row in inbound:
        echo = json.loads(row["echo_json"])
        if echo.get("book_id") == book_id and echo.get("bridge_sentence") and echo.get("quote"):
            from_shelf.append({**echo, "from_book": row["book_title"], "from_chapter": row["chapter_title"] or "",
                               "date": _date(row["created_at"])})

    sections = [s for s in [*sections, loose] if s["highlights"] or s["reflections"]]
    sources: dict[tuple[str, str], set[int]] = {}
    for s in sections:
        title = s["chapter"]["title"] if s["chapter"] else "Other pages"
        cited = [h["page"] for h in s["highlights"]]
        for r in s["reflections"]:
            cited += [m["page"] for m in r["corrected"] + r["revisit"] if m["quote"]]
            if r["echo"]:
                e = r["echo"]
                sources.setdefault((e["book_title"], e["chapter_title"]), set()).add(e["page"])
        if cited:
            sources.setdefault((book["title"], title), set()).update(cited)
    for t in proven:
        if t["source_page"]:
            sources.setdefault((book["title"], t["chapter_title"]), set()).add(t["source_page"])
    for c in carried:
        sources.setdefault((book["title"], c["chapter"]), set()).add(c["page"])
    for e in from_shelf:
        sources.setdefault((book["title"], e["chapter_title"]), set()).add(e["page"])

    opened = [c for c in book["chapters"] if c["completed_at"] or c["last_read_page"]]
    return {
        "id": book_id,
        "title": " ".join(book["title"].split()),
        "author": " ".join((book["author"] or "").split()),
        "cover": store.get_cover_path(book_id),
        "made": _date(dt.datetime.now(dt.timezone.utc).isoformat()),
        "chapter_count": len(book["chapters"]),
        "finished": book["completed_chapters"],
        "finished_on": _date(max(c["completed_at"] for c in book["chapters"]))
        if book["chapters"] and all(c["completed_at"] for c in book["chapters"]) else "",
        "progress": [(c["title"], _pages(c["start_page"], c["end_page"]), _progress(c)) for c in opened],
        "highlight_count": len(highlights),
        "reflection_count": len(recalls),
        "sections": sections,
        "transfers": transfers,
        "carried": carried,
        "from_shelf": from_shelf,
        # This book leads; borrowed books follow.
        "sources": sorted(((b, c, sorted(p)) for (b, c), p in sources.items()), key=lambda s: s[0] != book["title"]),
    }


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _record_title(ed: dict[str, Any]) -> str:
    return "Finished" if ed["finished_on"] else "Reading so far"


def _summary(ed: dict[str, Any]) -> str:
    if ed["finished_on"]:
        return f"{'Every chapter' if ed['chapter_count'] > 1 else 'The whole book'}, {ed['finished_on']}"
    return f"{ed['finished']} of {_count(ed['chapter_count'], 'chapter')} marked finished"


def _source_line(pages: list[int]) -> str:
    return ("p. " if len(pages) == 1 else "pp. ") + ", ".join(map(str, pages))


COLOPHON = (
    "Highlights are the book’s exact words, and page numbers count the pages Folio shows. Your remarks, reflections and answers "
    "appear in your own words. Folio wrote the observations, corrections, practice questions and links between books."
)
EMPTY = "No highlights or reflections yet. What you mark and say while reading will gather here."

# ---------------------------------------------------------------- Markdown


def _md(text: str) -> str:
    """Escape reader and book text so it can only ever render as plain words."""
    lines = []
    for line in str(text).splitlines():
        line = " ".join(line.split())
        line = re.sub(r"([\\`*_{}\[\]<>|~$])", r"\\\1", line)
        line = re.sub(r"&(?=#|\w+;)", r"\\&", line)
        line = line.replace("==", r"\=\=").replace("%%", r"\%\%")
        line = re.sub(r"^([-+#=])", r"\\\1", line)
        line = re.sub(r"^(\d+)([.)])", r"\1\\\2", line)
        lines.append(line)
    # Blank lines between the reader's lines keep their breaks when rendered.
    return "\n\n".join(line for line in lines if line)


def _md_line(text: str) -> str:
    return _md(" ".join(str(text).split()))


def _md_quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in _md(text).split("\n"))


def render_markdown(ed: dict[str, Any]) -> str:
    out = [
        "---\n"
        f"title: {json.dumps(ed['title'], ensure_ascii=False)}\n"
        + (f"author: {json.dumps(ed['author'], ensure_ascii=False)}\n" if ed["author"] else "")
        + f"made: {json.dumps(ed['made'])}\n---",
        f"# {_md_line(ed['title'])}",
    ]
    if ed["author"]:
        out.append(f"*{_md_line(ed['author'])}*")
    out.append(f"A personal reading edition · {ed['made']}")
    out.append(f"## {_record_title(ed)}")
    out.append(_summary(ed) + ".")
    if ed["progress"]:
        out.append("\n".join(f"- **{_md_line(t)}** ({p}): {state}" for t, p, state in ed["progress"]))
    if not (ed["sections"] or ed["from_shelf"] or ed["carried"]):
        out.append(EMPTY)
    for s in ed["sections"]:
        ch = s["chapter"]
        out.append(f"## {_md_line(ch['title']) if ch else 'Other pages'}")
        if ch:
            out.append(f"*{_pages(ch['start_page'], ch['end_page'])} · {_progress(ch)}*")
        for h in s["highlights"]:
            out.append(f"{_md_quote(h['quote'])}\n>\n> p. {h['page']} · {h['color']}")
            if h["note"]:
                out.append(f"**Your remark**\n\n{_md(h['note'])}")
        for r in s["reflections"]:
            out.append(f"### {r['kind']}, {r['date']}" + (f" ({r['pages']})" if r["pages"] else ""))
            out.append(_md_quote(r["text"]))
            if r["held"]:
                out.append("**What held**\n\n" + "\n".join(f"- {_md_line(x)}" for x in r["held"]))
            for label, items in (("Corrected by the text", r["corrected"]), (r["revisit_label"], r["revisit"])):
                if items:
                    out.append(f"**{label}**")
                for m in items:
                    if m["point"]:
                        out.append(_md_line(m["point"]))
                    if m["quote"]:
                        out.append(f"{_md_quote(m['quote'])}\n>\n> p. {m['page']}")
            if r["echo"]:
                e = r["echo"]
                out.append(f"**Across your shelf**\n\n{_md_line(e['bridge_sentence'])}")
                out.append(f"{_md_quote(e['quote'])}\n>\n> {_md_line(e['book_title'])}, "
                           f"{_md_line(e['chapter_title'])}, p. {e['page']}")
    if ed["transfers"]:
        out.append("## Ideas put to work")
        out.append("Answers that passed a transfer check.")
        for t in ed["transfers"]:
            out.append(f"**{_md_line(t['prompt'])}**")
            out.append(_md_quote(t["answer"]))
            out.append(_md_line(t["verdict"]))
            if t["source"]:
                out.append(f"*{_md_line(t['source'])} · {t['date']}*")
    if ed["carried"]:
        out.append("## Carried between sittings")
        for c in ed["carried"]:
            out.append(f"**{c['label']}**\n\n{_md_line(c['question'])}")
            if c["forgot"]:
                out.append(f"You had forgotten. The book says:\n\n{_md_quote(c['quote'])}")
            else:
                out.append(f"**Your answer**\n\n{_md_quote(c['answer'])}" if c["answer"] else "Still open.")
            out.append(f"*{_md_line(c['source'])} · {c['date']}*")
    if ed["from_shelf"]:
        out.append("## From elsewhere on your shelf")
        for e in ed["from_shelf"]:
            out.append(f"Reflecting on *{_md_line(e['from_book'])}*, {e['date']}: {_md_line(e['bridge_sentence'])}")
            out.append(f"{_md_quote(e['quote'])}\n>\n> {_md_line(e['chapter_title'])}, p. {e['page']}")
    out.append("## Sources")
    if ed["sources"]:
        out.append("\n".join(f"- *{_md_line(b)}*, {_md_line(c)}, {_source_line(p)}" for b, c, p in ed["sources"]))
    out.append(COLOPHON)
    return "\n\n".join(out) + "\n"


# ---------------------------------------------------------------- PDF

FORGOT = "I don’t remember"  # Saved by the return-visit card in static/tomorrow.js
PAGE = fitz.Rect(0, 0, 420, 595)  # A5
BODY = fitz.Rect(88, 64, PAGE.width - 44, PAGE.height - 62)
MARGIN_X = 26
INK, MUTED, RUST, GREEN, PAPER = "#1b302a", "#5b6861", "#a74226", "#173f34", "#fbfaf6"

# Charis SIL and the Noto Indic faces ship inside PyMuPDF, so nothing depends on system fonts.
CSS = f"""
* {{ overflow-wrap: break-word; }}
h2, h3, p, div {{ margin: 0; }}
body {{ margin: 0; font-family: serif; font-size: 10.5px; line-height: 1.55; color: {INK}; }}
h2 {{ font-size: 20px; line-height: 1.2; font-weight: normal; color: {GREEN}; }}
h3 {{ font-size: 8px; line-height: 1.4; font-family: sans-serif; font-weight: bold; color: {RUST}; margin-bottom: 4px; }}
p + p {{ margin-top: 5px; }}
.meta {{ font-size: 8.5px; line-height: 1.4; color: {MUTED}; }}
.quote {{ font-size: 11.5px; line-height: 1.6; }}
.note {{ font-style: italic; border-left: 1.5px solid {RUST}; padding-left: 10px; margin-top: 9px; }}
.voice {{ font-size: 11.5px; line-height: 1.6; }}
.source {{ border-left: 1.5px solid #c9cdbf; padding-left: 10px; margin-top: 8px; }}
.side {{ font-family: sans-serif; font-size: 7.5px; line-height: 1.3; color: {RUST}; text-align: right; }}
"""

FLUSH = "* { overflow-wrap: break-word; } body, p, div { margin: 0; }"

_EMOJI_RE = re.compile("[\U0001f000-\U0001faff]")


def _spell_emoji(match: re.Match[str]) -> str:
    # No bundled face has emoji. Name them rather than print an empty box.
    name = unicodedata.name(match[0], "")
    return "" if not name or name.startswith("EMOJI MODIFIER") else f"[{name.lower()}]"


def _h(text: Any) -> str:
    text = _EMOJI_RE.sub(_spell_emoji, str(text)).replace("\ufe0f", "")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")
    return html.escape(text)


def _paras(text: str, cls: str = "") -> str:
    return "".join(f'<p class="{cls}">{_h(p)}</p>' for p in text.splitlines() if p.strip())


def _source_html(quote: str, credit: str) -> str:
    credit = re.sub(r"(pp?\.) (?=\d)", "\\1\u00a0", credit)
    return f'<div class="source"><p>{_h(quote)}</p><p class="meta">{_h(credit)}</p></div>'


class _Press:
    """Sets self-contained pieces down the page, keeping each whole unless it is taller than most of a page."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()
        self.writer = fitz.DocumentWriter(self.buffer)
        self.device = None
        self.page = 0
        self.y = BODY.y0
        self.toc: list[list[Any]] = []

    def new_page(self) -> None:
        if self.device:
            self.writer.end_page()
        self.device = self.writer.begin_page(PAGE)
        self.page += 1
        self.y = BODY.y0

    def height(self, body: str) -> float:
        return fitz.Story(body, user_css=CSS).place(fitz.Rect(BODY.x0, 0, BODY.x1, 100_000))[1][3]

    def section(self, heading: str, outline: str, first: str = "") -> None:
        """Open a section on this page only when its heading and first piece sit comfortably below what is here."""
        needed = 48 + self.height(heading) + (24 + self.height(first) if first else 0)
        if self.y > BODY.y0 + BODY.height * 0.45 or BODY.y0 < self.y > BODY.y1 - needed:
            self.new_page()
        self.add(heading, gap=48, outline=outline)

    def add(self, body: str, *, gap: float = 0, side: str = "", outline: str = "") -> None:
        height = self.height(body)
        story = fitz.Story(body, user_css=CSS)
        room = BODY.y1 - self.y - (gap if self.y > BODY.y0 else 0)
        if not self.device or height > room and (height < BODY.height * 0.7 or room < BODY.height * 0.2):
            self.new_page()
        elif self.y > BODY.y0:
            self.y += gap
        if outline:
            self.toc.append([1, " ".join(outline.split()), self.page])
        if side:
            label = fitz.Story(f'<p class="side">{_h(side)}</p>', user_css=CSS)
            label.place(fitz.Rect(MARGIN_X, self.y + 4, BODY.x0 - 12, BODY.y1))
            label.draw(self.device)
        while True:
            more, filled = story.place(fitz.Rect(BODY.x0, self.y, BODY.x1, BODY.y1))
            story.draw(self.device)
            self.y = filled[3]
            if not more:
                break
            self.new_page()

    def close(self) -> fitz.Document:
        self.writer.end_page()
        self.writer.close()
        return fitz.open("pdf", self.buffer.getvalue())


def _short(date: str) -> str:
    day, month, year = date.split()
    return f"{day}\u00a0{month[:3]} {year}"


def _reflection_pieces(r: dict[str, Any]) -> list[tuple[str, str]]:
    """(html, margin label) pieces for one reflection, small enough to flow across pages."""
    where = f" on {r['pages']}" if r["pages"] else ""
    pieces = [(f"<h3>{r['kind']}{where}</h3>{_paras(r['text'], 'voice')}", _short(r["date"]))]
    if r["held"]:
        pieces.append(("<h3>What held</h3>" + "".join(f"<p>{_h(x)}</p>" for x in r["held"]), ""))
    for label, items in (("Corrected by the text", r["corrected"]), (r["revisit_label"], r["revisit"])):
        for i, m in enumerate(items):
            body = f"<h3>{label}</h3>" if i == 0 else ""
            if m["point"]:
                body += f"<p>{_h(m['point'])}</p>"
            if m["quote"]:
                body += _source_html(m["quote"], f"p. {m['page']}")
            pieces.append((body, ""))
    if r["echo"]:
        e = r["echo"]
        pieces.append((
            f"<h3>Across your shelf</h3><p>{_h(e['bridge_sentence'])}</p>"
            + _source_html(e["quote"], f"{e['book_title']}, {e['chapter_title']}, p. {e['page']}"), "",
        ))
    return pieces


def _cloth(cover: Any) -> tuple[float, float, float]:
    """The binding colour the app wears for this book. Mirrors clothFrom in static/bound.js."""
    pix = fitz.Pixmap(fitz.csRGB, fitz.Pixmap(str(cover)))
    hues: dict[int, list[tuple[float, float, float]]] = {}
    for y in range(17, pix.height, max(1, pix.height // 34)):
        for x in range(17, pix.width, max(1, pix.width // 24)):
            h, light, sat = colorsys.rgb_to_hls(*(v / 255 for v in pix.pixel(x, y)[:3]))
            hi = max(pix.pixel(x, y)[:3])
            if hi >= 25 and (hi - min(pix.pixel(x, y)[:3])) / hi >= 0.3:
                hues.setdefault(round(h * 15) % 15, []).append((h, light, sat))
    top = max(hues.values(), key=len, default=[])
    if len(top) < 60:
        return colorsys.hls_to_rgb(220 / 360, 0.21, 0.09)
    h, light, sat = (sum(v) / len(top) for v in zip(*top))
    return colorsys.hls_to_rgb(h, min(0.27, max(0.16, light)), min(0.56, max(0.28, sat)))


def _cover_page(doc: fitz.Document, ed: dict[str, Any]) -> None:
    page = doc.new_page(0, width=PAGE.width, height=PAGE.height)
    rgb = _cloth(ed["cover"]) if ed["cover"] else tuple(int(GREEN[i : i + 2], 16) / 255 for i in (1, 3, 5))
    page.draw_rect(page.rect, color=None, fill=rgb)
    top = 64.0
    if ed["cover"]:
        pix = fitz.Pixmap(str(ed["cover"]))
        height = 215.0
        width = min(height * pix.width / pix.height, PAGE.width - 96)
        height = width * pix.height / pix.width
        frame = fitz.Rect(48, top, 48 + width, top + height)
        page.draw_rect(frame + (3, 4, 3, 4), color=None, fill=tuple(v * 0.6 for v in rgb))
        page.insert_image(frame, filename=str(ed["cover"]))
        top = frame.y1 + 34
    else:
        top = 190
    title = ed["title"]
    size = 28 if len(title) < 45 else 22 if len(title) < 90 else 16
    author = f'<p style="font-size:12px;color:#d9dfce;margin-top:12px">{_h(ed["author"])}</p>' if ed["author"] else ""
    page.insert_htmlbox(
        fitz.Rect(48, top, PAGE.width - 48, PAGE.height - 96),
        f'<p style="font-family:serif;font-size:{size}px;line-height:1.15;color:#fbfaf6">{_h(title)}</p>'
        f'<div style="font-family:serif">{author}</div>',
        css=FLUSH,
    )
    page.insert_htmlbox(
        fitz.Rect(48, PAGE.height - 78, PAGE.width - 48, PAGE.height - 36),
        '<div style="font-family:serif;font-size:10.5px;line-height:1.45;color:#d9dfce">'
        f"<p>A personal reading edition</p><p>{ed['made']}</p></div>",
        css=FLUSH,
    )


def render_pdf(ed: dict[str, Any]) -> bytes:
    press = _Press()
    kept = [_count(ed[f"{noun}_count"], noun) for noun in ("highlight", "reflection") if ed[f"{noun}_count"]]
    summary = _summary(ed) + (f", with {' and '.join(kept)}" if kept else "")
    press.add(f"<h2>{_record_title(ed)}</h2><p style='margin-top:8px'>{summary}.</p>", outline=_record_title(ed))
    for title, pages, state in ed["progress"]:
        press.add(f'<p>{_h(title)}</p><p class="meta" style="margin-top:2px">{state}</p>', gap=14, side=pages)
    unopened = ed["chapter_count"] - len(ed["progress"])
    if unopened:
        press.add(f'<p class="meta">{_count(unopened, "chapter")} with no place kept yet.</p>', gap=18)
    if not (ed["sections"] or ed["from_shelf"] or ed["carried"]):
        press.add(f"<p>{EMPTY}</p>", gap=22)

    if ed["sections"]:
        press.new_page()  # The reading record stands on its own page.
    for s in ed["sections"]:
        ch = s["chapter"]
        title = ch["title"] if ch else "Other pages"
        meta = f"{_pages(ch['start_page'], ch['end_page'])} · {_progress(ch)}" if ch else ""
        heading = f'<h2>{_h(title)}</h2><p class="meta" style="margin-top:5px">{meta}</p>'
        pieces = []
        for h in s["highlights"]:
            note = f'<div class="note">{_paras(h["note"])}</div>' if h["note"] else ""
            pieces.append((
                f'<p class="quote"><span style="background-color:{SWASH[h["color"]]}">{_h(h["quote"])}</span></p>{note}',
                f"p. {h['page']}", 22,
            ))
        for r in s["reflections"]:
            for i, (body, side) in enumerate(_reflection_pieces(r)):
                pieces.append((body, side, 16 if i else 30))
        press.section(heading, title, pieces[0][0])
        for body, side, gap in pieces:
            press.add(body, gap=gap, side=side)

    if ed["transfers"]:
        press.section("<h2>Ideas put to work</h2><p class='meta' style='margin-top:5px'>Answers that passed a "
                      "transfer check.</p>", "Ideas put to work", f"<p>{_h(ed['transfers'][0]['prompt'])}</p>")
        for t in ed["transfers"]:
            press.add(f"<p>{_h(t['prompt'])}</p>", gap=24)
            press.add(f"<h3>Your answer</h3>{_paras(t['answer'], 'voice')}", gap=14)
            source = f'<p class="meta">{_h(t["source"])} · {t["date"]}</p>' if t["source"] else ""
            press.add(f"<h3>Folio’s note</h3><p>{_h(t['verdict'])}</p>{source}", gap=14)
    if ed["carried"]:
        for n, c in enumerate(ed["carried"]):
            question = f"<h3>{c['label']}</h3><p>{_h(c['question'])}</p>"
            if n == 0:
                press.section("<h2>Carried between sittings</h2>", "Carried between sittings", question)
            press.add(question, gap=24, side=_short(c["date"]))
            if c["forgot"]:
                press.add(f"<h3>You had forgotten</h3>{_source_html(c['quote'], c['source'])}", gap=14)
                continue
            press.add(f"<h3>Your answer</h3>{_paras(c['answer'], 'voice')}" if c["answer"] else "<p>Still open.</p>", gap=14)
            press.add(f'<p class="meta">{_h(c["source"])}</p>', gap=8)
    if ed["from_shelf"]:
        pieces = [
            f"<h3>While reading {_h(e['from_book'])}</h3><p>{_h(e['bridge_sentence'])}</p>"
            + _source_html(e["quote"], f"{e['chapter_title']}, p. {e['page']}")
            for e in ed["from_shelf"]
        ]
        press.section("<h2>From elsewhere on your shelf</h2>", "From elsewhere on your shelf", pieces[0])
        for e, body in zip(ed["from_shelf"], pieces):
            press.add(body, gap=24, side=_short(e["date"]))
    by_book: dict[str, str] = {}
    for book, chapter, pages in ed["sources"]:
        by_book.setdefault(book, f"<p><i>{_h(book)}</i></p>")
        by_book[book] += f'<p class="meta" style="margin-top:3px">{_h(chapter)}, {_source_line(pages)}</p>'
    closing = [*by_book.values(), f'<p class="meta">{COLOPHON}</p>']
    press.section("<h2>Sources</h2>", "Sources", closing[0])
    for body in closing:
        press.add(body, gap=16)

    with press.close() as doc:
        paper = tuple(int(PAPER[i : i + 2], 16) / 255 for i in (1, 3, 5))
        for number, page in enumerate(doc, start=2):
            page.draw_rect(page.rect, color=None, fill=paper, overlay=False)
            running = ed["title"] if len(ed["title"]) <= 60 else ed["title"][:59].rstrip() + "…"
            page.insert_htmlbox(
                fitz.Rect(BODY.x0, PAGE.height - 40, BODY.x1, PAGE.height - 20),
                f'<p style="font-family:serif;font-size:8.5px;color:{MUTED}">{_h(running)}</p>', css=FLUSH,
            )
            page.insert_htmlbox(
                fitz.Rect(MARGIN_X, PAGE.height - 40, BODY.x0 - 12, PAGE.height - 20),
                f'<p style="font-family:serif;font-size:8.5px;text-align:right;color:{RUST}">{number}</p>', css=FLUSH,
            )
        _cover_page(doc, ed)
        doc.set_toc([[1, "Cover", 1], *([level, title, page + 1] for level, title, page in press.toc)])
        doc.set_metadata({"title": f"{ed['title']}: a personal reading edition", "author": ed["author"],
                          "creator": "Folio", "producer": "Folio"})
        doc.subset_fonts()
        return doc.tobytes(garbage=4, deflate=True)


# ---------------------------------------------------------------- downloads


def _download(ed: dict[str, Any], content: bytes, extension: str, media_type: str) -> Response:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", ed["title"]).strip()[:80] or "Book"
    fallback = f"{lib_mod._slugify(ed['title'])}-reading-edition.{extension}"
    full = url_quote(f"{name} - reading edition.{extension}", safe="")
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{full}",
        "Cache-Control": "private, no-store",
    })


@router.get("/api/books/{book_id}/edition")
async def edition_summary(book_id: str) -> dict[str, Any]:
    """What the reader kept, for the page that greets a finished book."""
    ed = collect_edition(_store(), book_id)
    kept = [
        {"kind": "line", "text": h["quote"], "note": h["note"], "page": h["page"]}
        for s in ed["sections"] for h in s["highlights"]
    ] + [
        {"kind": "said", "text": r["text"], "note": "", "page": r["pages"]}
        for s in ed["sections"] for r in s["reflections"] if r["text"]
    ]
    return {"title": ed["title"], "finished_on": ed["finished_on"], "chapters": ed["chapter_count"],
            "kept": kept, "carried": ed["carried"]}


@router.get("/api/books/{book_id}/edition.pdf")
async def edition_pdf(book_id: str) -> Response:
    ed = collect_edition(_store(), book_id)
    return _download(ed, render_pdf(ed), "pdf", "application/pdf")


@router.get("/api/books/{book_id}/edition.md")
async def edition_markdown(book_id: str) -> Response:
    ed = collect_edition(_store(), book_id)
    return _download(ed, render_markdown(ed).encode("utf-8"), "md", "text/markdown; charset=utf-8")
