"""Deterministic tests for single-page Indic scan OCR, strict page mapping, lazy caching, and chapter reflow merging."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import library as lib_mod
import sarvam as sv


def _build_tagged_scanned_pdf(
    path: Path,
    num_pages: int = 20,
    *,
    blank_pages: set[int] | None = None,
    toc: list[list[Any]] | None = None,
) -> None:
    """Create a 0-text rasterized PDF where each page's pixel dimensions encode its 1-based page index.

    Every page has zero extractable PDF text (pure embedded PNG image), while stubs can read `round(page.rect.height) - 700`
    from the sliced PDF bytes to know which exact physical page(s) were sent to `parse_pdf_slice`.
    """
    blanks = blank_pages or set()
    images: list[tuple[int, bytes]] = []
    with fitz.open() as tmp:
        for idx in range(num_pages):
            pno = idx + 1
            h = 700 + pno
            pg = tmp.new_page(width=500, height=h)
            if pno not in blanks:
                pg.insert_text((48, 96), f"Raster scan page {pno}", fontsize=16)
            images.append((h, pg.get_pixmap(dpi=72, alpha=False).tobytes("png")))

    with fitz.open() as out:
        for h, png in images:
            pg = out.new_page(width=500, height=h)
            pg.insert_image(pg.rect, stream=png)
        if toc is not None:
            out.set_toc(toc)
        out.save(path, deflate=True)


def _decode_sliced_page_numbers(pdf_bytes: bytes) -> list[int]:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as sliced:
        return [int(round(sliced[i].rect.height)) - 700 for i in range(len(sliced))]


def _indic_page_markdown(pno: int, lang: str = "hi-IN", *, blank_pages: set[int] | None = None) -> str:
    if blank_pages and pno in blank_pages:
        return ""
    if lang == "ta-IN":
        return (
            f"# அத்தியாயம் {pno}: தமிழ் ஆவணப் பக்கம்\n\n"
            f"பக்கம் {pno} முதல் பத்தி கவனமான வாசிப்பையும் நினைவாற்றலையும் விளக்குகிறது. "
            f"UNIQUE_TA_P{pno}_ALPHA.\n\n"
            f"பக்கம் {pno} இரண்டாம் பத்தி தெளிவான குறிப்புகளை இணைக்கிறது. UNIQUE_TA_P{pno}_BETA."
        )
    # Default Hindi Devanagari (includes matras, dandas, ZWJ/ZWNJ, markdown image/divider/heading & trailing Devanagari folio)
    dev_digits = str(pno).translate(str.maketrans("0123456789", "०१२३४५६७८९"))
    return (
        f"<!-- docai page {pno} -->\n"
        f"# अध्याय {dev_digits}: एकाग्र अध्ययन\n\n"
        f"![scan_fig](page_{pno}.png)\n\n"
        f"पृष्ठ {dev_digits} का पहला अनुच्छेद बताता है कि गहरी एकाग्रता और स्मृति अभ्यास से समझ स्थायी बनती है। "
        f"ऱ्य\u200dक्ष UNIQUE_HI_P{pno}_FIRST।\n\n"
        f"---\n\n"
        f"पृष्ठ {dev_digits} का दूसरा अनुच्छेद स्पष्ट करता है कि छोटे-छोटे सत्रों में पढ़ना अधिक प्रभावी होता है। "
        f"UNIQUE_HI_P{pno}_SECOND।\ufffd\n\n"
        f"{dev_digits}"
    )


class RealisticDocAISarvam(sv.SarvamClient):
    """Emulates real `sarvam.parse_pdf_slice` schema: `{markdown: '\\n\\n---\\n\\n'.join(pages), pages: [...], elapsed_s}`."""

    def __init__(
        self,
        *,
        blank_pages: set[int] | None = None,
        extracted_chapters: list[dict[str, Any]] | None = None,
        rescued_title: str = "ध्यान और स्मृति की कला",
        rescued_author: str = "आचार्य रामचन्द्र",
    ):
        super().__init__("test-sarvam-key")
        self.blank_pages = blank_pages or set()
        self.extracted_chapters = extracted_chapters if extracted_chapters is not None else [
            {"title": "अध्याय १: एकाग्रता की नींव", "printed_page": 2}
        ]
        self.rescued_title = rescued_title
        self.rescued_author = rescued_author
        self.slice_calls: list[dict[str, Any]] = []

    async def parse_pdf_slice(
        self,
        http: Any,
        pdf_bytes: bytes,
        filename: str = "slice.pdf",
        language: str = "en-IN",
    ) -> dict[str, Any]:
        page_nums = _decode_sliced_page_numbers(pdf_bytes)
        self.slice_calls.append({"pages": page_nums, "language": language, "filename": filename})
        pages_md: list[str] = []
        for pno in page_nums:
            body = _indic_page_markdown(pno, language, blank_pages=self.blank_pages).strip()
            if body:
                pages_md.append(body)
        return {
            "markdown": "\n\n---\n\n".join(pages_md),
            "pages": pages_md,
            "elapsed_s": 0.12,
        }

    async def extract_toc(self, http: Any, front_pages_text: str) -> dict[str, Any]:
        return {
            "title": self.rescued_title,
            "author": self.rescued_author,
            "chapters": self.extracted_chapters,
        }

    async def triage_batch(self, http: Any, docs: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "is_book": True,
                    "is_book_prob": 0.96,
                    "shelf": "philosophy_mind",
                    "cognitive_load": 2.2,
                }
                for _ in docs
            ],
            "elapsed_ms": 9,
        }


def _setup_scanned_store(
    tmp_path: Path,
    *,
    num_pages: int = 20,
    blank_pages: set[int] | None = None,
    toc: list[list[Any]] | None = None,
) -> tuple[lib_mod.LibraryStore, dict[str, Any]]:
    books_dir = tmp_path / "books"
    books_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = books_dir / "indic_scan.pdf"
    effective_toc = [[1, "Scanned Chapter 1", 1]] if toc is None else toc
    _build_tagged_scanned_pdf(pdf_path, num_pages=num_pages, blank_pages=blank_pages, toc=effective_toc)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([books_dir], sarvam=None, min_pages=4, clear_existing=True))
    books = store.get_library_state()["books"]
    assert len(books) == 1
    book = store.get_book(books[0]["id"])
    assert book is not None and book["needs_ocr"] == 1
    return store, book


def test_single_page_ocr_early_and_late_pages_cache_annotations_and_no_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Single-page requests OCR ONLY that 1 page (early or late >16), cache persistently, expose ocr_blocks, and never leak later pages."""
    store, book = _setup_scanned_store(tmp_path, num_pages=22)
    stub = RealisticDocAISarvam()

    # Before any rescue or OCR, lazy tables are NOT created in _init_db
    with store._conn() as con:
        tables_before = {
            r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert "scan_ocr_books" not in tables_before
    assert "scan_ocr_pages" not in tables_before

    # Rescue in Hindi (slices front pages 1..8 into front_digest joined by \n\n---\n\n)
    res_rescue = asyncio.run(store.rescue_scanned_book(book["id"], stub, language="hi-IN"))
    assert res_rescue["book"]["title"] == "ध्यान और स्मृति की कला"
    assert len(stub.slice_calls) == 1
    assert stub.slice_calls[0]["pages"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert stub.slice_calls[0]["language"] == "hi-IN"

    rescued_book = store.get_book(book["id"])
    assert rescued_book is not None
    ch = rescued_book["chapters"][0]
    assert ch["start_page"] == 2 and ch["end_page"] == 22
    loaded_ch = store.get_chapter(ch["id"])
    assert loaded_ch is not None and loaded_ch["ocr_language"] == "hi-IN"

    monkeypatch.setattr(app_mod, "_store", store)
    monkeypatch.setattr(app_mod, "get_sarvam", lambda: stub)
    client = TestClient(app_mod.app)

    # 1. Early page request (page 2, within 1..16): MUST slice ONLY [2] (1 page, never 16!) and MUST NOT leak rescue pages 1 or 3..8!
    r_p2 = client.get(f"/api/chapters/{ch['id']}/text?page=2")
    assert r_p2.status_code == 200
    body_p2 = r_p2.json()
    assert stub.slice_calls[-1]["pages"] == [2]
    assert stub.slice_calls[-1]["language"] == "hi-IN"
    assert "UNIQUE_HI_P2_FIRST" in body_p2["text"]
    assert "UNIQUE_HI_P2_SECOND" in body_p2["text"]
    for other_p in (1, 3, 4, 5, 6, 7, 8, 18):
        assert f"UNIQUE_HI_P{other_p}_" not in body_p2["text"]
    # Markdown artifacts stripped cleanly while ZWJ/Devanagari preserved
    assert "![scan_fig]" not in body_p2["text"]
    assert "<!--" not in body_p2["text"]
    assert "\ufffd" not in body_p2["text"]
    assert "\n\n---\n\n" not in body_p2["text"]
    assert "ऱ्य\u200dक्ष" in body_p2["text"]
    assert "ocr_blocks" in body_p2 and len(body_p2["ocr_blocks"]) == 3
    assert "\n\n".join(b["text"] for b in body_p2["ocr_blocks"]) == body_p2["text"]

    # 2. Late page request (page 19 > 16): slices ONLY [19], reuses hi-IN, persists to SQLite, returns matching ocr_blocks
    calls_before_p19 = len(stub.slice_calls)
    r_p19 = client.get(f"/api/chapters/{ch['id']}/text?page=19")
    assert r_p19.status_code == 200
    body_p19 = r_p19.json()
    assert len(stub.slice_calls) == calls_before_p19 + 1
    assert stub.slice_calls[-1]["pages"] == [19]
    assert stub.slice_calls[-1]["language"] == "hi-IN"
    assert "UNIQUE_HI_P19_FIRST" in body_p19["text"]
    assert "UNIQUE_HI_P19_SECOND" in body_p19["text"]
    assert "UNIQUE_HI_P20_" not in body_p19["text"]
    assert "UNIQUE_HI_P2_" not in body_p19["text"]
    assert "ocr_blocks" in body_p19 and len(body_p19["ocr_blocks"]) == 3
    assert "\n\n".join(b["text"] for b in body_p19["ocr_blocks"]) == body_p19["text"]

    # 3. Repeat late-page request (and reopening a brand-new LibraryStore on disk) hits persistent cache with 0 OCR calls!
    r_p19_cached = client.get(f"/api/chapters/{ch['id']}/text?page=19")
    assert r_p19_cached.status_code == 200
    assert r_p19_cached.json() == body_p19
    assert len(stub.slice_calls) == calls_before_p19 + 1

    reopened_store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    reopened_text_19 = asyncio.run(reopened_store.get_page_clean_text(ch["id"], 19, sarvam=None))
    reopened_text_2 = asyncio.run(reopened_store.get_page_clean_text(ch["id"], 2, sarvam=None))
    assert reopened_text_19 == body_p19["text"]
    assert reopened_text_2 == body_p2["text"]

    # 4. Annotations (edition.py) and Bookmarks (library.py) work seamlessly on late Indic OCR blocks!
    para_text = body_p19["ocr_blocks"][1]["text"]
    quote_sub = "गहरी एकाग्रता और स्मृति अभ्यास"
    start_off = para_text.index(quote_sub)
    end_off = start_off + len(quote_sub)

    ann = client.post(
        f"/api/books/{book['id']}/annotations",
        json={
            "chapter_id": ch["id"],
            "page": 19,
            "block_idx": 1,
            "start_offset": start_off,
            "end_offset": end_off,
            "quote": quote_sub,
            "note": "महत्वपूर्ण विचार",
            "color": "sage",
        },
    )
    assert ann.status_code == 200
    assert ann.json()["quote"] == quote_sub
    assert ann.json()["page"] == 19

    bm = client.post(f"/api/chapters/{ch['id']}/bookmark", json={"page": 19, "block_idx": 1})
    assert bm.status_code == 200
    saved_bm = next(b for b in bm.json()["books"] if b["id"] == book["id"])["bookmark"]
    assert saved_bm["page"] == 19
    assert saved_bm["passage"] == para_text


def test_placeholder_handling_never_traps_cache_offline_or_from_legacy_db(tmp_path: Path):
    """Offline placeholder must never be persisted as real OCR, and pre-existing DB placeholders must be replaced when Sarvam is available."""
    store, book = _setup_scanned_store(tmp_path, num_pages=18)
    ch = book["chapters"][0]

    # 1. Offline requests return placeholder string without persisting it to chapters.reflow_md
    off_page = asyncio.run(store.get_page_clean_text(ch["id"], 17, sarvam=None))
    assert off_page.startswith("_Scanned page")
    off_reflow = asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=None))
    assert off_reflow["markdown"].startswith("_Scanned page")
    assert store.get_chapter(ch["id"])["reflow_md"] == ""

    # 2. Simulate legacy DB rows polluted with both whole-chapter placeholder and per-page `### Page N` placeholder
    with store._conn() as con:
        con.execute(
            "UPDATE chapters SET reflow_md = ? WHERE id = ?",
            ("_Scanned page — configure SARVAM_API_KEY to reflow via Document AI._", ch["id"]),
        )

    stub = RealisticDocAISarvam()
    live_p17 = asyncio.run(store.get_page_clean_text(ch["id"], 17, sarvam=stub))
    assert "UNIQUE_HI_P17_FIRST" in live_p17
    assert not live_p17.startswith("_Scanned page")
    assert stub.slice_calls[-1]["pages"] == [17]

    # Inject a bogus per-page placeholder on page 5 alongside real page 17 and verify page 5 still triggers live OCR
    with store._conn() as con:
        cur_md = store.get_chapter(ch["id"])["reflow_md"]
        con.execute(
            "UPDATE chapters SET reflow_md = ? WHERE id = ?",
            (f"### Page 5\n\n_Scanned page — configure SARVAM_API_KEY._\n\n{cur_md}", ch["id"]),
        )

    live_p5 = asyncio.run(store.get_page_clean_text(ch["id"], 5, sarvam=stub))
    assert "UNIQUE_HI_P5_FIRST" in live_p5
    assert stub.slice_calls[-1]["pages"] == [5]
    updated_md = store.get_chapter(ch["id"])["reflow_md"]
    assert "_Scanned page" not in updated_md
    assert "UNIQUE_HI_P5_FIRST" in updated_md and "UNIQUE_HI_P17_FIRST" in updated_md


def test_merge_single_pages_concurrent_safety_and_full_chapter_reflow_with_blank_page(tmp_path: Path):
    """Concurrent single-page OCRs deduplicate/merge safely, and full chapter reflow reuses cached pages, batches >16p, and handles blank pages without shifting."""
    # 20-page book (chapter pp. 2..20 = 19 pages) where page 4 is a blank illustration page
    store, book = _setup_scanned_store(tmp_path, num_pages=20, blank_pages={4})
    stub = RealisticDocAISarvam(
        blank_pages={4},
        extracted_chapters=[{"title": "பகுதி 1", "printed_page": 2}],
        rescued_title="தமிழ் நூல்",
    )
    asyncio.run(store.rescue_scanned_book(book["id"], stub, language="ta-IN"))
    ch = store.get_book(book["id"])["chapters"][0]
    assert ch["start_page"] == 2 and ch["end_page"] == 20
    stub.slice_calls.clear()

    # 1. Concurrent single-page requests: two identical requests for p.18 + one for p.6 + one for blank p.4
    async def _run_concurrent() -> tuple[str, str, str, str]:
        return await asyncio.gather(
            store.get_page_clean_text(ch["id"], 18, sarvam=stub),
            store.get_page_clean_text(ch["id"], 18, sarvam=stub),
            store.get_page_clean_text(ch["id"], 6, sarvam=stub),
            store.get_page_clean_text(ch["id"], 4, sarvam=stub),
        )

    t18_a, t18_b, t6, t4 = asyncio.run(_run_concurrent())
    assert t18_a == t18_b and "UNIQUE_TA_P18_ALPHA" in t18_a
    assert "UNIQUE_TA_P6_ALPHA" in t6
    assert t4 == ""  # Blank scanned page returns clean empty string (never placeholder when Sarvam ran)

    # Page 18 was deduplicated to ONE Document AI call despite two concurrent callers; all calls used ta-IN
    requested_slices = [c["pages"] for c in stub.slice_calls]
    assert requested_slices.count([18]) == 1
    assert requested_slices.count([6]) == 1
    assert requested_slices.count([4]) == 1
    assert all(c["language"] == "ta-IN" for c in stub.slice_calls)

    # Both page 6 and late page 18 survived concurrent writes in chapters.reflow_md; repeat blank page 4 also hits cache
    stub.slice_calls.clear()
    assert asyncio.run(store.get_page_clean_text(ch["id"], 4, sarvam=stub)) == ""
    assert asyncio.run(store.get_page_clean_text(ch["id"], 6, sarvam=stub)) == t6
    assert asyncio.run(store.get_page_clean_text(ch["id"], 18, sarvam=stub)) == t18_a
    assert stub.slice_calls == []

    # 2. Full chapter reflow across all 19 chapter pages (2..20): MUST skip already-cached {4, 6, 18} (only 16 missing pages -> 1 batch call!)
    ref = asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=stub))
    assert ref["source"] == "document_ai"
    assert len(stub.slice_calls) == 1
    expected_missing = [p for p in range(2, 21) if p not in {4, 6, 18}]
    assert len(expected_missing) == 16
    assert stub.slice_calls[0]["pages"] == expected_missing
    assert stub.slice_calls[0]["language"] == "ta-IN"

    # Every non-blank page 2..20 (including previously cached 6 and 18!) is present on its EXACT page number
    for p in range(2, 21):
        page_txt = asyncio.run(store.get_page_clean_text(ch["id"], p, sarvam=stub))
        if p == 4:
            assert page_txt == ""
        else:
            assert f"UNIQUE_TA_P{p}_ALPHA" in page_txt
            assert f"UNIQUE_TA_P{p}_BETA" in page_txt

    # Repeat get_chapter_reflow hits full cache with 0 API calls
    stub.slice_calls.clear()
    ref_cached = asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=stub))
    assert ref_cached["source"] == "cached"
    assert ref_cached["markdown"] == ref["markdown"]
    assert stub.slice_calls == []


def test_chapter_reflow_disambiguates_unvisited_blank_page_without_shifting_later_text(tmp_path: Path):
    """When get_chapter_reflow encounters an unvisited blank page in a batch, real parse_pdf_slice returns N-1 items; reflow must never shift later pages onto the blank page."""
    store, book = _setup_scanned_store(tmp_path, num_pages=5, blank_pages={2})
    stub = RealisticDocAISarvam(blank_pages={2})
    ch = book["chapters"][0]

    ref = asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=stub, language="hi-IN"))
    assert ref["source"] == "document_ai"
    assert "### Page 2\n" not in ref["markdown"]

    # Page 1 has P1, Page 2 is blank "", Page 3 has ONLY P3 (never shifted onto Page 2!)
    assert "UNIQUE_HI_P1_FIRST" in asyncio.run(store.get_page_clean_text(ch["id"], 1, sarvam=None))
    assert asyncio.run(store.get_page_clean_text(ch["id"], 2, sarvam=None)) == ""
    p3 = asyncio.run(store.get_page_clean_text(ch["id"], 3, sarvam=None))
    assert "UNIQUE_HI_P3_FIRST" in p3 and "UNIQUE_HI_P2_" not in p3 and "UNIQUE_HI_P4_" not in p3


def test_rescue_language_change_invalidates_stale_pre_rescue_ocr_cache(tmp_path: Path):
    """If a page was OCR'd in default en-IN before rescue, rescuing the book in hi-IN purges stale en-IN OCR and re-OCRs in hi-IN."""
    store, book = _setup_scanned_store(tmp_path, num_pages=10)
    stub = RealisticDocAISarvam(extracted_chapters=[])
    ch = book["chapters"][0]

    # Pre-rescue single-page call defaults to en-IN
    pre_txt = asyncio.run(store.get_page_clean_text(ch["id"], 3, sarvam=stub))
    assert stub.slice_calls[-1] == {"pages": [3], "language": "en-IN", "filename": f"page_{ch['id']}_3.pdf"}
    assert pre_txt

    # Now user rescues book explicitly choosing Tamil (ta-IN)
    asyncio.run(store.rescue_scanned_book(book["id"], stub, language="ta-IN"))
    stub.slice_calls.clear()

    # Subsequent call on page 3 MUST NOT serve stale en-IN cache — it must re-OCR page 3 in ta-IN!
    post_txt = asyncio.run(store.get_page_clean_text(ch["id"], 3, sarvam=stub))
    assert len(stub.slice_calls) == 1
    assert stub.slice_calls[0]["pages"] == [3]
    assert stub.slice_calls[0]["language"] == "ta-IN"
    assert "UNIQUE_TA_P3_ALPHA" in post_txt


def test_strict_page_mapping_rejects_leaked_multi_page_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Mismatched multi-page `pages` or `markdown` responses must raise SarvamAPIError (HTTP 502) and never cache leaked text."""
    store, book = _setup_scanned_store(tmp_path, num_pages=8)
    ch = book["chapters"][0]

    class ExtraPagesSarvam(sv.SarvamClient):
        async def parse_pdf_slice(self, http, pdf_bytes, filename="slice.pdf", language="en-IN"):
            return {
                "markdown": "Page 3 text\n\n---\n\nLeaked page 4 text",
                "pages": ["Page 3 text", "Leaked page 4 text"],
                "elapsed_s": 0.1,
            }

    with pytest.raises(sv.SarvamAPIError, match="Could not match scanned text"):
        asyncio.run(store.get_page_clean_text(ch["id"], 3, sarvam=ExtraPagesSarvam("dummy")))
    assert store.get_chapter(ch["id"])["reflow_md"] == ""

    class MarkdownOnlyLeakingSarvam(sv.SarvamClient):
        async def parse_pdf_slice(self, http, pdf_bytes, filename="slice.pdf", language="en-IN"):
            return {
                "markdown": "Page 3 text\n\n---\n\nLeaked page 4 text",
                "elapsed_s": 0.1,
            }

    with pytest.raises(sv.SarvamAPIError, match="Could not match scanned text"):
        asyncio.run(store.get_page_clean_text(ch["id"], 3, sarvam=MarkdownOnlyLeakingSarvam("dummy")))
    assert store.get_chapter(ch["id"])["reflow_md"] == ""

    class BrokenBatchSarvam(sv.SarvamClient):
        async def parse_pdf_slice(self, http, pdf_bytes, filename="slice.pdf", language="en-IN"):
            return {"markdown": "Only one page always", "pages": ["Only one page always"], "elapsed_s": 0.1}

    with pytest.raises(sv.SarvamAPIError, match="Could not match scanned text"):
        asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=BrokenBatchSarvam("dummy")))
    assert store.get_chapter(ch["id"])["reflow_md"] == ""

    # API surfaces 502 cleanly without polluting cache
    monkeypatch.setattr(app_mod, "_store", store)
    monkeypatch.setattr(app_mod, "get_sarvam", lambda: ExtraPagesSarvam("dummy"))
    client = TestClient(app_mod.app)
    resp = client.get(f"/api/chapters/{ch['id']}/text?page=3")
    assert resp.status_code == 502


def test_long_chapter_multi_batch_reflow_front_page_isolation_and_spoiler_free_unfold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Reflow >16 missing pages batches <=16 pages per call, caches front-matter pages without leaking into chapter reflow, and feeds spoiler-free unfold."""
    store, book = _setup_scanned_store(tmp_path, num_pages=22)
    stub = RealisticDocAISarvam()
    asyncio.run(store.rescue_scanned_book(book["id"], stub, language="hi-IN"))
    ch = store.get_book(book["id"])["chapters"][0]
    assert ch["start_page"] == 2 and ch["end_page"] == 22
    stub.slice_calls.clear()

    # 1. Requesting front-matter page 1 (outside ch 2..22) caches in scan_ocr_pages without polluting ch.reflow_md
    p1_txt = asyncio.run(store.get_page_clean_text(ch["id"], 1, sarvam=stub))
    assert "UNIQUE_HI_P1_FIRST" in p1_txt
    assert stub.slice_calls == [{"pages": [1], "language": "hi-IN", "filename": f"page_{ch['id']}_1.pdf"}]
    assert asyncio.run(store.get_page_clean_text(ch["id"], 1, sarvam=stub)) == p1_txt
    assert len(stub.slice_calls) == 1
    assert "UNIQUE_HI_P1_" not in store.get_chapter(ch["id"])["reflow_md"]

    # 2. Full chapter reflow across 21 chapter pages (2..22) batches into [16 pages, 5 pages] using hi-IN
    stub.slice_calls.clear()
    ref = asyncio.run(store.get_chapter_reflow(ch["id"], sarvam=stub))
    assert ref["source"] == "document_ai"
    assert [c["pages"] for c in stub.slice_calls] == [list(range(2, 18)), list(range(18, 23))]
    assert all(c["language"] == "hi-IN" for c in stub.slice_calls)
    assert "### Page 2\n" in ref["markdown"] and "### Page 22\n" in ref["markdown"]
    assert "UNIQUE_HI_P1_" not in ref["markdown"]

    # 3. Spoiler-free /unfold on late OCR page 21 sees preceding paragraph 1 on page 21, NEVER paragraph 2 or page 22!
    captured_unfold: dict[str, str] = {}

    class UnfoldInspectSarvam(RealisticDocAISarvam):
        async def unfold_paragraph(self, http, *, book_title, chapter_title, paragraph_text, preceding_text=""):
            captured_unfold["preceding"] = preceding_text
            captured_unfold["target"] = paragraph_text
            return {
                "gloss": "Short study sessions consolidate long-term comprehension cleanly.",
                "anchor_terms": ["सत्रों", "एकाग्रता"],
                "preserve_terms": [],
                "english_rendering": "Second paragraph of page 21 explains that reading in short sessions is more effective.",
                "elapsed_ms": 5,
            }

    unfold_stub = UnfoldInspectSarvam()
    monkeypatch.setattr(app_mod, "_store", store)
    monkeypatch.setattr(app_mod, "get_sarvam", lambda: unfold_stub)
    client = TestClient(app_mod.app)

    blocks_21 = client.get(f"/api/chapters/{ch['id']}/text?page=21").json()["ocr_blocks"]
    assert unfold_stub.slice_calls == []  # Served strictly from cache
    assert len(blocks_21) == 3

    uf = client.post(
        f"/api/chapters/{ch['id']}/unfold",
        json={
            "page": 21,
            "block_idx": 2,
            "paragraph_text": blocks_21[2]["text"],
            "language_code": "en-IN",
        },
    )
    assert uf.status_code == 200
    assert "UNIQUE_HI_P21_FIRST" in captured_unfold["preceding"]
    assert "UNIQUE_HI_P21_SECOND" not in captured_unfold["preceding"]
    assert "UNIQUE_HI_P22_" not in captured_unfold["preceding"]

