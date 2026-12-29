"""Tests for book_find.py: FTS5 escaped literal search (incl. Indic), OCR/unindexed/EPUB fallbacks, and locator."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import types
import unicodedata
import zipfile
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import book_find
import library as lib_mod


def _make_client(store: lib_mod.LibraryStore, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Use the real app.app when all sibling modules are importable, else mount book_find.router directly."""
    try:
        import app as app_mod

        monkeypatch.setattr(app_mod, "_store", store)
        return TestClient(app_mod.app)
    except ModuleNotFoundError:
        stub = types.SimpleNamespace(get_store=lambda: store)
        monkeypatch.setitem(sys.modules, "app", stub)
        mini = FastAPI()
        mini.include_router(book_find.router)
        return TestClient(mini)


def _put_text(page: fitz.Page, y: float, text: str, *, fontsize: float = 11, fontname: str = "helv") -> None:
    page.insert_textbox(fitz.Rect(48, y, 540, y + 180), text, fontsize=fontsize, fontname=fontname)


def _build_pdf(path: Path) -> None:
    """Create a multi-chapter PDF covering phrases, punctuation/FTS operators, and wrapped hyphens."""
    with fitz.open() as doc:
        p1 = doc.new_page(width=595, height=842)
        _put_text(p1, 100, "The Harbour Atlas\nBy Mira Sen", fontsize=20)

        p2 = doc.new_page(width=595, height=842)
        _put_text(p2, 60, "Chapter 1: The Brass Astrolabe", fontsize=16)
        _put_text(
            p2,
            110,
            "The brass astrolabe rested beside the harbour map while the watchman calibrated self-attention "
            "filters in C++ with O(n^2) bounds. Do not confuse this with another instrument.",
        )

        p3 = doc.new_page(width=595, height=842)
        _put_text(p3, 60, "Chapter 1 continued", fontsize=14)
        _put_text(
            p3,
            110,
            "We tested OR, AND, NOT, and NEAR as literal words alongside \"quoted\" markers and foo*bar "
            "expressions. Meanwhile the harbour bell rang softly at dusk.",
        )

        p4 = doc.new_page(width=595, height=842)
        _put_text(p4, 60, "Chapter 2: Crossing the Fjord", fontsize=16)
        _put_text(
            p4,
            110,
            "Early in the morning the ferry left the harbour. Hours later a young boy spotted an astrolabe "
            "gleaming inside the brass lantern box.",
        )

        p5 = doc.new_page(width=595, height=842)
        _put_text(p5, 60, "Chapter 2: Lantern Notes", fontsize=14)
        _put_text(
            p5,
            110,
            "The brass astrolabe appeared a second time in the logbook, confirming the neigh-\nbourhood route.",
        )

        doc.set_toc([
            [1, "Chapter 1: The Brass Astrolabe", 2],
            [1, "Chapter 2: Crossing the Fjord", 4],
        ])
        doc.save(path)


def _build_blank_scan_pdf(path: Path, pages: int = 5) -> None:
    """Create a zero-text scanned PDF (blank vector pages) to test OCR fallback."""
    with fitz.open() as doc:
        for _ in range(pages):
            pg = doc.new_page(width=595, height=842)
            pg.draw_rect(fitz.Rect(40, 40, 555, 800), color=(0.8, 0.8, 0.8))
        doc.save(path)


def _build_epub(path: Path) -> None:
    """Create a valid minimal DRM-free EPUB with two chapters (English + Devanagari)."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Monsoon Almanac</dc:title><dc:language>en</dc:language></metadata>"
            "<manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="c1"/><itemref idref="c2"/></spine>'
            "</package>",
        )
        zf.writestr(
            "c1.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<h1>Chapter One</h1>"
            "<p>The silver barometer trembled before the monsoon rain reached the courtyard.</p>"
            "</body></html>",
        )
        zf.writestr(
            "c2.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<h1>Chapter Two</h1>"
            "<p>After sunset the courtyard smelled of wet earth, jasmine, and fresh cardamom tea.</p>"
            "</body></html>",
        )


def _insert_synthetic_book(
    store: lib_mod.LibraryStore,
    *,
    book_id: str,
    path: Path,
    title: str,
    pages: int,
    chapters: list[tuple[str, int, str, int, int, str]],
    needs_ocr: int = 0,
    ocr_done: int = 0,
    passages: list[tuple[int, str]] | None = None,
) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with store._conn() as con:
        con.execute(
            """
            INSERT INTO books (
                id, path, filename, sha256_head, title, author, pages, size_mb,
                avg_chars, needs_ocr, ocr_done, is_book, is_book_prob, shelf,
                cognitive_load, source_root, created_at
            ) VALUES (?, ?, ?, ?, ?, '', ?, 0.1, ?, ?, ?, 1, 0.99, 'fiction_narrative', 1.5, ?, ?)
            """,
            (book_id, str(path), path.name, book_id, title, pages, 0 if needs_ocr else 800, needs_ocr, ocr_done, str(path.parent), now),
        )
        for cid, idx, ctitle, sp, ep, reflow_md in chapters:
            con.execute(
                """
                INSERT INTO chapters (id, book_id, idx, title, start_page, end_page, est_min, source, snippet, reflow_md)
                VALUES (?, ?, ?, ?, ?, ?, 5, 'toc', '', ?)
                """,
                (cid, book_id, idx, ctitle, sp, ep, reflow_md),
            )
        if passages is not None and store.has_search:
            con.executemany(
                "INSERT INTO passages(book, page, body) VALUES(?, ?, ?)",
                [(book_id, pno, body) for pno, body in passages],
            )


def test_fts5_exact_escaped_literals_no_spoilers_and_snippets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    pdf_path = books_dir / "harbour_atlas.pdf"
    _build_pdf(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([books_dir], sarvam=None, min_pages=4, clear_existing=True))
    book = store.get_library_state()["books"][0]
    client = _make_client(store, monkeypatch)

    # No spoilers before searching: empty, whitespace, and 1-char queries return empty hits with 200.
    for empty_q in ("", "   ", "a"):
        r = client.get(f"/api/books/{book['id']}/find", params={"q": empty_q})
        assert r.status_code == 200
        body = r.json()
        assert body["hits"] == []
        assert body["total"] == 0
        assert body["source"] == "idle"

    # Unknown book -> 404.
    assert client.get("/api/books/nonexistent_book/find", params={"q": "astrolabe"}).status_code == 404

    # Exact phrase prioritized ahead of scattered all-words match, in chronological page order.
    r = client.get(f"/api/books/{book['id']}/find", params={"q": "brass astrolabe"})
    assert r.status_code == 200
    data = r.json()
    assert data["source"] == "fts5"
    assert [h["page"] for h in data["hits"]] == [2, 5, 4]
    assert data["hits"][0]["phrase_match"] is True
    assert data["hits"][1]["phrase_match"] is True
    assert data["hits"][2]["phrase_match"] is False
    # Parts reconstruct snippet verbatim and highlight the exact query words.
    for hit in data["hits"]:
        assert "".join(p["t"] for p in hit["parts"]) == hit["snippet"]
        assert any(p["m"] for p in hit["parts"])

    # Explicit quoted phrase excludes scattered non-adjacent matches.
    r_quoted = client.get(f"/api/books/{book['id']}/find", params={"q": '"brass astrolabe"'})
    assert r_quoted.status_code == 200
    assert [h["page"] for h in r_quoted.json()["hits"]] == [2, 5]

    # Wrapped hyphenated word repaired during indexing/cleaning.
    r_hyph = client.get(f"/api/books/{book['id']}/find", params={"q": "neighbourhood"})
    assert [h["page"] for h in r_hyph.json()["hits"]] == [5]

    # Exact literal escaping: FTS5 operators, punctuation, quotes, wildcards must NEVER crash or act as syntax.
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "NOT"}).json()["hits"]] == [2, 3]
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "OR NEAR"}).json()["hits"]] == [3]
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "self-attention"}).json()["hits"]] == [2]
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "C++"}).json()["hits"]] == [2]
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "O(n^2)"}).json()["hits"]] == [2]
    assert [h["page"] for h in client.get(f"/api/books/{book['id']}/find", params={"q": "foo*bar"}).json()["hits"]] == [3]
    # Wildcard '*' is escaped literally: 'astro*' MUST NOT prefix-match 'astrolabe'!
    assert client.get(f"/api/books/{book['id']}/find", params={"q": "astro*"}).json()["hits"] == []
    # Malformed FTS5 syntax strings never cause 500s.
    for nasty in ('"unbalanced', 'a:b', '^start', '(broken)', '---', '...', '""'):
        resp = client.get(f"/api/books/{book['id']}/find", params={"q": nasty})
        assert resp.status_code == 200


def test_indic_exact_literal_words_and_grapheme_safe_snippets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dummy_pdf = tmp_path / "indic.pdf"
    _build_blank_scan_pdf(dummy_pdf, pages=4)
    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    _insert_synthetic_book(
        store,
        book_id="indic01",
        path=dummy_pdf,
        title="भारतीय साहित्य",
        pages=4,
        chapters=[
            ("indic01_c01", 1, "अध्याय १", 1, 2, ""),
            ("indic01_c02", 2, "अध्याय २", 3, 4, ""),
        ],
        passages=[
            (1, "नमस्ते दुनिया और भारतीय साहित्य में कविता की भूमिका अत्यंत महत्वपूर्ण है।"),
            (2, "नमस्ता दुनिया — यह अलग स्वर चिह्न वाला शब्द है।"),
            (3, "தமிழ் இலக்கியம் மற்றும் வரலாறு மிகவும் பழமையானது."),
            (4, "বাংলা সাহিত্যে রবীন্দ্রনাথের গীতাঞ্জলি বিশ্বসাহিত্যে অমর।"),
        ],
    )
    client = _make_client(store, monkeypatch)

    # Devanagari vowel-matra precision: 'नमस्ते' matches ONLY page 1, NOT page 2 ('नमस्ता')!
    r_hi = client.get("/api/books/indic01/find", params={"q": "नमस्ते"})
    assert r_hi.status_code == 200
    hits_hi = r_hi.json()["hits"]
    assert [h["page"] for h in hits_hi] == [1]
    assert hits_hi[0]["chapter_id"] == "indic01_c01"
    # Verify highlighted match preserves full grapheme cluster including trailing matra 'े'.
    matched_parts = [p["t"] for p in hits_hi[0]["parts"] if p["m"]]
    assert matched_parts == ["नमस्ते"]
    assert "".join(p["t"] for p in hits_hi[0]["parts"]) == hits_hi[0]["snippet"]
    # No part may start with a lone combining mark (split grapheme cluster).
    for part in hits_hi[0]["parts"]:
        assert unicodedata.category(part["t"][0])[0] != "M"

    # Multi-word Devanagari phrase
    r_phrase = client.get("/api/books/indic01/find", params={"q": "नमस्ते दुनिया"})
    assert [h["page"] for h in r_phrase.json()["hits"]] == [1]
    assert r_phrase.json()["hits"][0]["phrase_match"] is True

    # Partial Devanagari stem 'नमस्त' must NOT match 'नमस्ते' or 'नमस्ता'.
    assert client.get("/api/books/indic01/find", params={"q": "नमस्त"}).json()["hits"] == []

    # Tamil with pulli (combining virama)
    r_ta = client.get("/api/books/indic01/find", params={"q": "தமிழ் இலக்கியம்"})
    assert [h["page"] for h in r_ta.json()["hits"]] == [3]
    assert [p["t"] for p in r_ta.json()["hits"][0]["parts"] if p["m"]] == ["தமிழ் இலக்கியம்"]

    # Bengali
    r_bn = client.get("/api/books/indic01/find", params={"q": "রবীন্দ্রনাথের"})
    assert [h["page"] for h in r_bn.json()["hits"]] == [4]
    assert [p["t"] for p in r_bn.json()["hits"][0]["parts"] if p["m"]] == ["রবীন্দ্রনাথের"]


def test_unindexed_backfill_cached_ocr_and_no_fts5_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    pdf_path = books_dir / "harbour_atlas.pdf"
    _build_pdf(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([books_dir], sarvam=None, min_pages=4, clear_existing=True))
    book = store.get_library_state()["books"][0]

    # 1. Simulate an older unindexed book (or user-restored filtered book) by clearing its passages rows.
    with store._conn() as con:
        con.execute("DELETE FROM passages WHERE book = ?", (book["id"],))
        assert con.execute("SELECT COUNT(*) FROM passages WHERE book = ?", (book["id"],)).fetchone()[0] == 0

    client = _make_client(store, monkeypatch)
    r1 = client.get(f"/api/books/{book['id']}/find", params={"q": "astrolabe"})
    assert r1.status_code == 200
    assert [h["page"] for h in r1.json()["hits"]] == [2, 4, 5]

    # Backfill populated passages once; a second query does not duplicate rows.
    with store._conn() as con:
        count_after_first = con.execute("SELECT COUNT(*) FROM passages WHERE book = ?", (book["id"],)).fetchone()[0]
    assert count_after_first == 5
    r2 = client.get(f"/api/books/{book['id']}/find", params={"q": "harbour"})
    assert [h["page"] for h in r2.json()["hits"]] == [1, 2, 3, 4]
    with store._conn() as con:
        assert con.execute("SELECT COUNT(*) FROM passages WHERE book = ?", (book["id"],)).fetchone()[0] == 5

    # 2. Scanned book with cached OCR in chapters.reflow_md + zero-OCR scanned book.
    scan_pdf = tmp_path / "scanned.pdf"
    _build_blank_scan_pdf(scan_pdf, pages=6)
    _insert_synthetic_book(
        store,
        book_id="scan_ocr",
        path=scan_pdf,
        title="Rescued Scan",
        pages=6,
        needs_ocr=1,
        ocr_done=1,
        chapters=[
            (
                "scan_ocr_c01",
                1,
                "Part I",
                1,
                3,
                "### Page 2\n\nThe monsoon lighthouse flickered across the estuary.\n\n### Page 3\n\nQuiet tides returned by dawn.",
            ),
            ("scan_ocr_c02", 2, "Part II", 4, 6, ""),
        ],
    )
    r_ocr = client.get("/api/books/scan_ocr/find", params={"q": "lighthouse"})
    assert r_ocr.status_code == 200
    ocr_data = r_ocr.json()
    assert ocr_data["source"] == "ocr"
    assert [h["page"] for h in ocr_data["hits"]] == [2]
    assert ocr_data["hits"][0]["chapter_id"] == "scan_ocr_c01"
    assert "lighthouse" in ocr_data["hits"][0]["snippet"]

    scan_empty_pdf = tmp_path / "scanned_empty.pdf"
    _build_blank_scan_pdf(scan_empty_pdf, pages=6)
    _insert_synthetic_book(
        store,
        book_id="scan_empty",
        path=scan_empty_pdf,
        title="Unrescued Scan",
        pages=6,
        needs_ocr=1,
        ocr_done=0,
        chapters=[("scan_empty_c01", 1, "Section 1", 1, 6, "")],
    )
    r_empty = client.get("/api/books/scan_empty/find", params={"q": "lighthouse"})
    assert r_empty.status_code == 200
    assert r_empty.json()["hits"] == []
    assert r_empty.json()["needs_ocr"] is True
    assert r_empty.json()["source"] == "unsearchable"

    # 3. Simulated environment without FTS5 table still finds exact matches via fast direct fallback.
    with store._conn() as con:
        con.execute("DROP TABLE passages")
    r_no_fts = client.get(f"/api/books/{book['id']}/find", params={"q": "brass astrolabe"})
    assert r_no_fts.status_code == 200
    assert r_no_fts.json()["source"] == "scan"
    assert [h["page"] for h in r_no_fts.json()["hits"]] == [2, 5, 4]


def test_epub_search_and_page_locator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    epub_path = tmp_path / "monsoon_almanac.epub"
    _build_epub(epub_path)
    pdf_path = tmp_path / "harbour.pdf"
    _build_pdf(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    with fitz.open(epub_path) as doc:
        n_pages = len(doc)
    _insert_synthetic_book(
        store,
        book_id="epub01",
        path=epub_path,
        title="Monsoon Almanac",
        pages=n_pages,
        chapters=[
            ("epub01_c01", 1, "Chapter One", 1, 1, ""),
            ("epub01_c02", 2, "Chapter Two", 2, max(2, n_pages), ""),
        ],
    )
    _insert_synthetic_book(
        store,
        book_id="pdf01",
        path=pdf_path,
        title="The Harbour Atlas",
        pages=5,
        chapters=[
            ("pdf01_c01", 1, "Chapter 1: The Brass Astrolabe", 2, 3, ""),
            ("pdf01_c02", 2, "Chapter 2: Crossing the Fjord", 4, 5, ""),
        ],
    )
    client = _make_client(store, monkeypatch)

    # EPUB lazy backfill + search works identically to PDF.
    r_ep = client.get("/api/books/epub01/find", params={"q": "silver barometer"})
    assert r_ep.status_code == 200
    assert [h["page"] for h in r_ep.json()["hits"]] == [1]
    assert r_ep.json()["hits"][0]["chapter_id"] == "epub01_c01"

    r_ep2 = client.get("/api/books/epub01/find", params={"q": "cardamom"})
    assert [h["page"] for h in r_ep2.json()["hits"]] == [2]
    assert r_ep2.json()["hits"][0]["chapter_id"] == "epub01_c02"

    # Locator returns normalized % boxes on both PDF and EPUB pages, and respects whole-word boundaries.
    loc_not = client.get("/api/books/pdf01/locate", params={"page": 2, "q": "not"})
    assert loc_not.status_code == 200
    rects = loc_not.json()["rects"]
    # Page 2 has one exact word 'not' and one substring inside 'another' -> locator must return exactly 1 rect!
    assert len(rects) == 1
    rc = rects[0]
    assert 0 <= rc["x"] <= 100 and 0 <= rc["y"] <= 100 and rc["w"] > 0 and rc["h"] > 0

    loc_ep = client.get("/api/books/epub01/locate", params={"page": 1, "q": "barometer"})
    assert loc_ep.status_code == 200
    assert len(loc_ep.json()["rects"]) >= 1

    # Missing book on locate -> 404.
    assert client.get("/api/books/missing/locate", params={"page": 1, "q": "test"}).status_code == 404


def test_truncation_smart_quotes_hybrid_ocr_and_missing_file_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pdf_path = tmp_path / "vanishing.pdf"
    _build_pdf(pdf_path)
    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    _insert_synthetic_book(
        store,
        book_id="hybrid01",
        path=pdf_path,
        title="Hybrid Atlas",
        pages=5,
        chapters=[
            ("hybrid01_c01", 1, "Part 1", 1, 3, ""),
            ("hybrid01_c02", 2, "Part 2", 4, 5, "### Page 5\n\nOCR recovered the twilight astrolabe note."),
        ],
        passages=[
            (1, "We don\u2019t doubt the harbour astrolabe."),
            (2, "Another astrolabe rested by the pier."),
            (3, "A third astrolabe hung near the map."),
            (4, "Quiet wind over the water."),
        ],
    )
    # Remove the underlying PDF file from disk: FTS5 + cached OCR must still serve search cleanly.
    pdf_path.unlink()
    client = _make_client(store, monkeypatch)

    # Limit truncation reports total & truncated accurately and merges FTS5 + cached OCR page 5.
    r_lim = client.get("/api/books/hybrid01/find", params={"q": "astrolabe", "limit": 2})
    assert r_lim.status_code == 200
    d_lim = r_lim.json()
    assert d_lim["source"] == "fts5+ocr"
    assert d_lim["total"] == 4
    assert d_lim["truncated"] is True
    assert [h["page"] for h in d_lim["hits"]] == [1, 2]

    r_all = client.get("/api/books/hybrid01/find", params={"q": "astrolabe", "limit": 10})
    assert [h["page"] for h in r_all.json()["hits"]] == [1, 2, 3, 5]

    # ASCII apostrophe matches typographic curly apostrophe in PDF text.
    r_quote = client.get("/api/books/hybrid01/find", params={"q": "don't"})
    assert [h["page"] for h in r_quote.json()["hits"]] == [1]

    # Locator degrades gracefully to [] (never 500) when the original PDF file is missing.
    r_loc = client.get("/api/books/hybrid01/locate", params={"page": 1, "q": "astrolabe"})
    assert r_loc.status_code == 200
    assert r_loc.json()["rects"] == []


def test_ligatures_soft_hyphens_cached_index_and_pdf_rects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Latin ligatures (ﬁ ﬂ ﬀ ﬃ ﬄ) and soft hyphens normalize in text/index/search/locate without NFKC on Indic."""
    pdf_path = tmp_path / "ligatures.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page(width=420, height=595)
        p1.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>Suddenly it \ufb02ashed across the \ufb01eld, o\ufb00ered a di\ufb03cult ba\ufb04e, "
            "and \ufb01nished with an expres\u00adsion of wonder.</p>",
        )
        p2 = doc.new_page(width=420, height=595)
        p2.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>The second page simply confirms everything was \ufb01nished cleanly.</p>",
        )
        doc.save(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    # Insert ALREADY-CACHED dirty rows (pre-fix FTS5 index containing raw ligatures and soft hyphens!)
    _insert_synthetic_book(
        store,
        book_id="lig01",
        path=pdf_path,
        title="Ligature Test",
        pages=2,
        chapters=[("lig01_c01", 1, "Chapter 1", 1, 2, "")],
        passages=[
            (1, "Suddenly it \ufb02ashed across the \ufb01eld, o\ufb00ered a di\ufb03cult ba\ufb04e, and \ufb01nished with an expres\u00adsion of wonder."),
            (2, "The second page simply confirms everything was \ufb01nished cleanly."),
        ],
    )
    client = _make_client(store, monkeypatch)

    for word, expected_pages in [
        ("flashed", [1]),
        ("field", [1]),
        ("offered", [1]),
        ("difficult", [1]),
        ("baffle", [1]),
        ("expression", [1]),
        ("finished", [1, 2]),
    ]:
        r = client.get("/api/books/lig01/find", params={"q": word})
        assert r.status_code == 200
        assert [h["page"] for h in r.json()["hits"]] == expected_pages, f"Failed for {word}"
        # Returned snippets never leak raw ligature glyphs
        for h in r.json()["hits"]:
            assert not any(c in h["snippet"] for c in "\ufb00\ufb01\ufb02\ufb03\ufb04\u00ad")

    # PDF highlight rectangles still match ligature words on the page!
    for word in ("flashed", "field", "offered", "difficult", "baffle", "finished"):
        loc = client.get("/api/books/lig01/locate", params={"page": 1, "q": word})
        assert loc.status_code == 200
        assert len(loc.json()["rects"]) == 1, f"Missing PDF locate rect for {word}"

    # Non-NFKC guarantee for Indic: nukta/decomposed Devanagari sequences must NOT be NFKC-collapsed unexpectedly
    indic_nukta = "स\u0921\u093cक"  # सड़क with explicit Dda + Nukta (U+0921 U+093C)
    cleaned_indic = book_find._normalize_ligatures(indic_nukta)
    assert cleaned_indic == indic_nukta

    # Real Alice EPUB check when available: flashed, field, finished all found + locate rects match
    alice_epub = Path("/tmp/folio_epub_test/alice_epub3.epub")
    if alice_epub.is_file():
        ing = asyncio.run(store.ingest_uploaded_pdf("alice_epub3.epub", alice_epub.read_bytes(), sarvam=None))
        aid = ing["book"]["id"]
        assert [h["page"] for h in client.get(f"/api/books/{aid}/find", params={"q": "flashed"}).json()["hits"]] == [4]
        assert [h["page"] for h in client.get(f"/api/books/{aid}/find", params={"q": "field"}).json()["hits"]] == [4]
        fin_hits = client.get(f"/api/books/{aid}/find", params={"q": "finished"}).json()["hits"]
        assert len(fin_hits) == 12
        assert len(client.get(f"/api/books/{aid}/locate", params={"page": 4, "q": "flashed"}).json()["rects"]) == 1
        assert len(client.get(f"/api/books/{aid}/locate", params={"page": 4, "q": "field"}).json()["rects"]) == 1


def test_phrase_search_highlights_only_phrase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Multi-word phrase queries must highlight ONLY the phrase, never stray 'a', 'to', 'said'."""
    pdf_path = tmp_path / "phrase_fury.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page(width=420, height=595)
        p1.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>“Mine is a long and a sad tale!” said the Mouse, turning to Alice, and sighing.</p>"
            "<p>“Fury said to a mouse, That he met in the house, Let us both go to law.”</p>",
        )
        p2 = doc.new_page(width=420, height=595)
        p2.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>Said cunning old Fury. Then Alice said to a little mouse and to a bird and said to a crab.</p>",
        )
        doc.save(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    _insert_synthetic_book(
        store,
        book_id="fury01",
        path=pdf_path,
        title="Phrase Test",
        pages=2,
        chapters=[("fury01_c01", 1, "Chapter 1", 1, 2, "")],
    )
    client = _make_client(store, monkeypatch)

    r = client.get("/api/books/fury01/find", params={"q": "Fury said to a mouse"})
    assert r.status_code == 200
    hits = r.json()["hits"]
    # Exact phrase exists on p.1 -> scattered noisy p.2 is excluded; count is 1, not 29x
    assert [h["page"] for h in hits] == [1]
    assert hits[0]["phrase_match"] is True
    assert hits[0]["count"] == 1
    marked = [p["t"] for p in hits[0]["parts"] if p["m"]]
    assert marked == ["Fury said to a mouse"]

    # Locate on p.1 marks ONLY the phrase boxes (y in second paragraph), NOT stray "a"/"to"/"said" in paragraph 1
    loc = client.get("/api/books/fury01/locate", params={"page": 1, "q": "Fury said to a mouse"})
    assert loc.status_code == 200
    rects = loc.json()["rects"]
    assert 1 <= len(rects) <= 2
    assert all(rc["y"] > 10.0 for rc in rects)

    # Real Alice EPUB check when available
    alice_epub = Path("/tmp/folio_epub_test/alice_epub3.epub")
    if alice_epub.is_file():
        ing = asyncio.run(store.ingest_uploaded_pdf("alice_epub3.epub", alice_epub.read_bytes(), sarvam=None))
        aid = ing["book"]["id"]
        ra = client.get(f"/api/books/{aid}/find", params={"q": "Fury said to a mouse"}).json()
        assert [h["page"] for h in ra["hits"]] == [18]
        assert ra["hits"][0]["count"] == 1
        assert [p["t"] for p in ra["hits"][0]["parts"] if p["m"]] == ["Fury said to a mouse"]
        loc_a = client.get(f"/api/books/{aid}/locate", params={"page": 18, "q": "Fury said to a mouse"}).json()
        assert len(loc_a["rects"]) == 2
