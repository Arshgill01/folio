"""Deterministic synthetic and real-holdout tests for Clean Text extraction, reading order, and PDF bookmark mapping."""
from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import library as lib_mod
import recall_verification as rv

CORPUS = Path(os.environ.get("FOLIO_TEST_PDFS", ROOT / "tests" / "pdfs"))
HOLDOUT_PRIDE = CORPUS / "pride-and-prejudice.pdf"
HOLDOUT_THINKPYTHON = CORPUS / "thinkpython2.pdf"


def _put_line(page: fitz.Page, pos: tuple[float, float], text: str, *, fontsize: float = 10, bold: bool = False, mono: bool = False) -> None:
    font = fitz.Font("cour" if mono else ("tibo" if bold else "tiro"))
    tw = fitz.TextWriter(page.rect)
    tw.append(pos, text, font=font, fontsize=fontsize)
    tw.write_text(page)


def _build_synthetic_novel_pdf(path: Path) -> None:
    """Build a 4-page classic novel PDF exercising drop-caps, indented dialogue, hyphens, and running footers."""
    with fitz.open() as doc:
        # Page 1: Title page
        p1 = doc.new_page(width=324, height=486)
        _put_line(p1, (44, 130), "Synthetic Novel", fontsize=22, bold=True)
        _put_line(p1, (44, 160), "By Jane Test", fontsize=11)

        # Page 2: Chapter 1 with mid-word drop-cap 'I', indented dialogue with zero extra paragraph gap,
        # wrapped hyphens, and bottom 85% running footer containing PUA + replacement glyphs.
        p2 = doc.new_page(width=324, height=486)
        _put_line(p2, (52, 66), "Chapter 1", fontsize=20, bold=True)
        _put_line(p2, (51, 133), "I", fontsize=28)
        _put_line(p2, (61, 120), "t is a truth universally acknowledged, that a single man in", fontsize=10)
        _put_line(p2, (61, 132), "possession of a good fortune, must be in want of a wife.", fontsize=10)
        _put_line(p2, (64, 144), "However little known the feelings or views of such a man", fontsize=10)
        _put_line(p2, (52, 156), "may be on his first entering a neigh-", fontsize=10)
        _put_line(p2, (52, 168), "bourhood, this truth is well-established in every household.", fontsize=10)
        _put_line(p2, (64, 180), "Mr. Bennet replied that he had not.", fontsize=10)
        _put_line(p2, (64, 192), "‘But it is,’ returned she; ‘for Mrs. Long has just been here,", fontsize=10)
        _put_line(p2, (52, 204), "and she told me all about it without reserva-", fontsize=10)
        _put_line(p2, (52, 216), "tion.’", fontsize=10)
        _put_line(p2, (64, 228), "‘YOU want to tell me, and I have no objection to hear-", fontsize=10)
        _put_line(p2, (52, 240), "ing it.’", fontsize=10)
        _put_line(p2, (52, 417), "\uf645\ufffd", fontsize=7)
        _put_line(p2, (215, 417), "Synthetic Novel", fontsize=7)

        # Page 3: Standalone-word drop-cap 'A ' + split top running header + compound/acronym hyphens + code block
        p3 = doc.new_page(width=612, height=792)
        _put_line(p3, (86, 68), "2", fontsize=10, bold=True)
        _put_line(p3, (320, 68), "Chapter 1. The way of the program", fontsize=10, bold=True)
        _put_line(p3, (86, 100), "1.1", fontsize=14, bold=True)
        _put_line(p3, (118, 100), "What is a program?", fontsize=14, bold=True)
        _put_line(p3, (86, 148), "A ", fontsize=28)
        _put_line(p3, (112, 134), "few days later, computer scientists combined formal think-", fontsize=10)
        _put_line(p3, (112, 146), "ing with KL-", fontsize=10)
        _put_line(p3, (86, 158), "divergence and self-", fontsize=10)
        _put_line(p3, (86, 170), "attention models. Read more at https://docs.", fontsize=10)
        _put_line(p3, (86, 182), "python.org/3/tutorial.", fontsize=10)
        _put_line(p3, (86, 206), ">>> 40 + 2", fontsize=10, mono=True)
        _put_line(p3, (86, 218), "42", fontsize=10, mono=True)
        _put_line(p3, (86, 242), "The interpreter evaluates the arithmetic expres\u00ad", fontsize=10)
        _put_line(p3, (86, 254), "sion and prints the result immediately.", fontsize=10)

        # Page 4: Full-width heading above paired two-column prose + bottom folio number
        p4 = doc.new_page(width=612, height=792)
        _put_line(p4, (150, 95), "Section 2: Paired Column Architecture Overview", fontsize=15, bold=True)
        p4.insert_textbox(
            fitz.Rect(54, 130, 286, 360),
            "Left column first paragraph describes how calibrate-\nd thermal buffers stabilize pressure across shifts.\n\n"
            "Left column second paragraph keeps the primary intake valve closed during startup.",
            fontsize=10,
            fontname="tiro",
        )
        p4.insert_textbox(
            fitz.Rect(326, 130, 558, 360),
            "Right column third paragraph warns operators against opening bypass lines prematurely.\n\n"
            "Right column fourth paragraph verifies redundant gauge readings before release.",
            fontsize=10,
            fontname="tiro",
        )
        _put_line(p4, (302, 748), "4", fontsize=9)

        doc.set_toc([[1, "Chapter 1", 2]])
        doc.save(path)


def test_synthetic_dropcaps_hyphens_paragraphs_footers_and_columns(tmp_path: Path):
    pdf_path = tmp_path / "synthetic_novel.pdf"
    _build_synthetic_novel_pdf(pdf_path)

    with fitz.open(pdf_path) as doc:
        # Page 2: drop-cap 'I', indented dialogue split, de-hyphenation, bottom footer + PUA stripped
        blocks_p2, paras_p2 = lib_mod._extract_page_elements(doc[1])
        assert paras_p2[0] == "Chapter 1"
        assert paras_p2[1] == (
            "It is a truth universally acknowledged, that a single man in "
            "possession of a good fortune, must be in want of a wife."
        )
        assert paras_p2[2] == (
            "However little known the feelings or views of such a man "
            "may be on his first entering a neighbourhood, this truth is well-established in every household."
        )
        assert paras_p2[3] == "Mr. Bennet replied that he had not."
        assert paras_p2[4] == (
            "‘But it is,’ returned she; ‘for Mrs. Long has just been here, "
            "and she told me all about it without reservation.’"
        )
        assert paras_p2[5] == "‘YOU want to tell me, and I have no objection to hearing it.’"
        joined_p2 = "\n\n".join(paras_p2)
        assert "Synthetic Novel" not in joined_p2
        assert "\uf645" not in joined_p2 and "\ufffd" not in joined_p2

        # Every body_block maps 1-to-1 to clean_paragraphs with distinct, ordered PDF bounding boxes
        assert len(blocks_p2) == 5
        for idx, blk in enumerate(blocks_p2):
            assert blk["idx"] == idx
            assert blk["text"] in paras_p2
            if idx > 0:
                assert blk["y"] > blocks_p2[idx - 1]["y"]
        # Block 0 bbox covers the drop-cap 'I' on the left (x0 ~ 51 / 324 = 15.7%)
        assert blocks_p2[0]["x"] <= 16.2

        # Recall verification shares the exact same drop-cap + footer-clean extraction
        rv_text_p2 = rv.extract_page_text(doc[1], chapter_title="Chapter 1")
        assert rv_text_p2.startswith("It is a truth universally acknowledged")
        assert "Synthetic Novel" not in rv_text_p2
        assert "\uf645" not in rv_text_p2

        # Page 3: split running header stripped, '1.1 What is a program?' coalesced, standalone 'A ' drop-cap,
        # compound/acronym hyphens ('KL-divergence', 'self-attention') preserved, soft hyphen & URL repaired
        blocks_p3, paras_p3 = lib_mod._extract_page_elements(doc[2])
        joined_p3 = "\n\n".join(paras_p3)
        assert "2 Chapter 1. The way of the program" not in joined_p3
        assert paras_p3[0] == "1.1 What is a program?"
        assert paras_p3[1] == (
            "A few days later, computer scientists combined formal thinking with "
            "KL-divergence and self-attention models. Read more at https://docs.python.org/3/tutorial."
        )
        assert paras_p3[2] == ">>> 40 + 2\n42"
        assert paras_p3[3] == "The interpreter evaluates the arithmetic expression and prints the result immediately."
        assert len(blocks_p3) == 2

        # Page 4: paired two-column reading order preserved (all left column before right column) + bottom folio stripped
        blocks_p4, paras_p4 = lib_mod._extract_page_elements(doc[3])
        assert paras_p4[0] == "Section 2: Paired Column Architecture Overview"
        assert len(blocks_p4) == 4
        texts_p4 = [b["text"] for b in blocks_p4]
        assert "Left column first paragraph" in texts_p4[0]
        assert "calibrated thermal buffers" in texts_p4[0]
        assert "Left column second paragraph" in texts_p4[1]
        assert "Right column third paragraph" in texts_p4[2]
        assert "Right column fourth paragraph" in texts_p4[3]
        assert blocks_p4[0]["x"] < 40.0 and blocks_p4[1]["x"] < 40.0
        assert blocks_p4[2]["x"] > 50.0 and blocks_p4[3]["x"] > 50.0
        assert all(p != "4" for p in paras_p4)


def test_clean_reader_bookmark_and_unfold_mapping_via_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Bookmarks created from Clean Text paragraphs must map to real original PDF blocks and coordinates."""
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    pdf_path = books_dir / "synthetic_novel.pdf"
    _build_synthetic_novel_pdf(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([books_dir], sarvam=None, min_pages=4, clear_existing=True))
    monkeypatch.setattr(app_mod, "_store", store)
    client = TestClient(app_mod.app)

    books = client.get("/api/library").json()["books"]
    assert len(books) == 1
    book_detail = client.get(f"/api/books/{books[0]['id']}").json()
    ch = book_detail["chapters"][0]

    clean_res = client.get(f"/api/chapters/{ch['id']}/text?page=2")
    assert clean_res.status_code == 200
    clean_paras = [p.strip() for p in re.split(r"\n{2,}", clean_res.json()["text"]) if p.strip()]

    blk_res = client.get(f"/api/chapters/{ch['id']}/blocks?page=2")
    assert blk_res.status_code == 200
    page_blocks = blk_res.json()["blocks"]

    # Simulate static/index.html clean-text paragraph -> pageBlocks.findIndex(b => b.text === p) mapping
    mapped_indices = [
        next((b["idx"] for b in page_blocks if b["text"] == p), -1)
        for p in clean_paras
        if not (len(p) < 80 and not re.search(r"[.!?][”’\"')]*\s*$", p))
    ]
    assert mapped_indices == list(range(len(page_blocks)))

    # Bookmarking a mid-page dialogue paragraph (block_idx=3) saves the exact split dialogue passage
    target_idx = 3
    bm = client.post(
        f"/api/chapters/{ch['id']}/bookmark",
        json={"page": 2, "block_idx": target_idx},
    )
    assert bm.status_code == 200
    saved_mark = bm.json()["books"][0]["bookmark"]
    assert saved_mark["page"] == 2
    assert saved_mark["block_idx"] == target_idx
    assert saved_mark["passage"] == page_blocks[target_idx]["text"]
    assert saved_mark["passage"].startswith("‘But it is,’ returned she;")
    # Highlight box on the original PDF covers ONLY this dialogue paragraph, not the whole page
    assert 35.0 <= page_blocks[target_idx]["y"] <= 45.0
    assert page_blocks[target_idx]["h"] < 12.0


@pytest.mark.skipif(not HOLDOUT_PRIDE.is_file(), reason="Holdout pride-and-prejudice.pdf not present")
def test_holdout_pride_and_prejudice_clean_text_and_bookmarks(tmp_path: Path):
    with fitz.open(HOLDOUT_PRIDE) as doc:
        blocks_p2, paras_p2 = lib_mod._extract_page_elements(doc[1])
        assert paras_p2[0] == "Chapter 1"
        assert paras_p2[1] == (
            "It is a truth universally acknowledged, that a single man in "
            "possession of a good fortune, must be in want of a wife."
        )
        # Dialogue between Mr. and Mrs. Bennet is split into distinct paragraphs, not collapsed into 1 wall
        assert len(paras_p2) == 11
        # Even short spoken lines and responses must be available to annotate.
        assert [b["text"] for b in blocks_p2] == paras_p2[1:]
        assert blocks_p2[5]["text"] == "Mr. Bennet made no answer."
        assert blocks_p2[8]["text"] == "This was invitation enough."
        assert "Mr. Bennet replied that he had not." in paras_p2
        assert "‘YOU want to tell me, and I have no objection to hearing it.’" in paras_p2
        assert all("hear- ing" not in p for p in paras_p2)
        assert all("Pride and Prejudice" not in p for p in paras_p2)

        # Every clickable body block matches an extracted clean paragraph 1-to-1 in strict top-to-bottom order
        clean_set = set(paras_p2)
        for i, blk in enumerate(blocks_p2):
            assert blk["idx"] == i
            assert blk["text"] in clean_set
            if i > 0:
                assert blk["y"] > blocks_p2[i - 1]["y"]

        # Sweep all 479 pages: all 61 chapters keep their drop-caps, zero PUA/\ufffd glyphs, zero leaked footers
        chapter_starts = 0
        for pno in range(len(doc)):
            _, ps = lib_mod._extract_page_elements(doc[pno])
            joined = "\n\n".join(ps)
            assert not re.search(r"[\ufffd\ue000-\uf8ff]", joined), f"PUA/replacement glyph on page {pno + 1}"
            if pno > 0:
                assert "Planet eBook" not in joined, f"Leaked footer on page {pno + 1}"
                assert all(p != "Pride and Prejudice" for p in ps), f"Leaked title footer on page {pno + 1}"
            assert not re.findall(r"\b[a-z]{2,}-\s+[a-z]{2,}\b", joined), f"Broken wrap hyphen on page {pno + 1}"
            if ps and re.fullmatch(r"Chapter \d+", ps[0]) and len(ps) >= 2:
                chapter_starts += 1
                first_body = ps[1].lstrip("‘“\"'")
                assert first_body and first_body[0].isupper(), f"Missing drop-cap on page {pno + 1}: {ps[1][:40]!r}"
        assert chapter_starts == 61

    # Verify real LibraryStore get_page_clean_text + bookmark round-trip on Pride and Prejudice
    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    ingested = asyncio.run(store.ingest_uploaded_pdf("pride-and-prejudice.pdf", HOLDOUT_PRIDE.read_bytes(), sarvam=None))
    book = store.get_book(ingested["book"]["id"])
    assert book and book["chapters"]
    ch1 = next(c for c in book["chapters"] if c["start_page"] <= 2 <= c["end_page"])
    clean_p2 = asyncio.run(store.get_page_clean_text(ch1["id"], 2, sarvam=None))
    assert clean_p2.startswith("Chapter 1\n\nIt is a truth universally acknowledged")
    assert "hearing it." in clean_p2 or "hearing it.’" in clean_p2
    state_after = store.bookmark(ch1["id"], 2, 0)
    saved_bm = next(b for b in state_after["books"] if b["id"] == book["id"])["bookmark"]
    assert saved_bm["passage"].startswith("It is a truth universally acknowledged")


@pytest.mark.skipif(not HOLDOUT_THINKPYTHON.is_file(), reason="Holdout thinkpython2.pdf not present")
def test_holdout_thinkpython2_clean_text_dehyphenation_and_headers(tmp_path: Path):
    with fitz.open(HOLDOUT_THINKPYTHON) as doc:
        blocks_p23, paras_p23 = lib_mod._extract_page_elements(doc[22])
        joined_p23 = "\n\n".join(paras_p23)
        for repaired in ("thinking", "specifically", "systems", "behavior", "Problem solving", "searching"):
            assert repaired in joined_p23
        for broken in ("think- ing", "specifi- cally", "sys- tems", "behav- ior", "solv- ing", "search- ing"):
            assert broken not in joined_p23
        assert "1.1 What is a program?" in paras_p23
        assert len(blocks_p23) == 9

        # Hanging-indent definition list on p. 35 ('Syntax error: ... struc-\nture.') merges without breaking mid-word
        _, paras_p35 = lib_mod._extract_page_elements(doc[34])
        joined_p35 = "\n\n".join(paras_p35)
        assert "rules about that structure. For example" in joined_p35
        assert "2.8. Debugging 13" not in joined_p35

        # Sweep all 240 pages: zero leaked running headers
        for pno in range(len(doc)):
            _, ps = lib_mod._extract_page_elements(doc[pno])
            if ps:
                assert not re.match(
                    r"^(?:\d+\s+Chapter\s+\d+\.|\d+\.\d+\.\s+.+\s+\d+|Contents\s+[ivxlcdm]+)$",
                    ps[0],
                ), f"Leaked running header on page {pno + 1}: {ps[0]!r}"


def _multiset_words(text: str):
    from collections import Counter

    cleaned = lib_mod._normalize_latin_ligatures(lib_mod._STRIP_GLYPHS_RE.sub("", text))
    cleaned = re.sub(r"(?<=[A-Za-z])-\s*(?=[A-Za-z])", "", cleaned)
    return Counter(re.findall(r"[A-Za-z0-9\u0900-\u0d7f\u00c0-\u024f]+", cleaned.lower()))


def test_no_word_loss_across_corpus_and_no_ligature_leaks(tmp_path: Path):
    """Every page of Alice, Metamorphosis, demo_library PDFs, and Meditations must keep every body word."""
    import epub_reader

    lig_or_shy_re = re.compile(r"[\ufb00-\ufb06\u00ad]")
    demo_dir = ROOT / "demo_library"
    pdf_paths = sorted(demo_dir.glob("*.pdf"))
    assert pdf_paths, "demo_library PDFs must be present"

    # 1. Demo PDFs + Meditations: clean words equal page words minus running header/footer/page number
    for pdf_path in pdf_paths:
        with fitz.open(pdf_path) as doc:
            for pno, pg in enumerate(doc, 1):
                _, paras = lib_mod._extract_page_elements(pg)
                joined = "\n\n".join(paras)
                assert not lig_or_shy_re.search(joined), f"Ligature/SHY leaked in {pdf_path.name} p.{pno}"
                raw_w = _multiset_words(pg.get_text("text"))
                para_w = _multiset_words(joined)
                missing = raw_w - para_w
                extra = para_w - raw_w
                assert not extra, f"Unexpected extra words in {pdf_path.name} p.{pno}: {dict(extra)}"
                if missing:
                    ph = float(pg.rect.height or 1.0)
                    d = pg.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
                    margin_texts = []
                    for b in d.get("blocks", []):
                        if b.get("type", 0) != 0:
                            continue
                        for ln in b.get("lines", []):
                            y0 = ln["bbox"][1]
                            if pno > 1 and (y0 / ph < 0.10 or y0 / ph > 0.84):
                                margin_texts.append("".join(s["text"] for s in ln["spans"]))
                    unexplained = missing - _multiset_words(" ".join(margin_texts))
                    assert not unexplained, f"Lost body words in {pdf_path.name} p.{pno}: {dict(unexplained)}"

    # 2. Gutenberg EPUBs (Alice and Metamorphosis): strict 0-word-loss across every single page
    epub_dir = Path("/tmp/folio_epub_test")
    alice_epub = epub_dir / "alice_epub3.epub"
    if alice_epub.is_file():
        alice_proxy = epub_reader.ensure_epub_pdf_proxy(alice_epub, data_dir=tmp_path, book_id="alice").proxy_pdf_path
        with fitz.open(alice_proxy) as doc:
            for pno, pg in enumerate(doc, 1):
                _, paras = lib_mod._extract_page_elements(pg)
                joined = "\n\n".join(paras)
                assert not lig_or_shy_re.search(joined), f"Ligature/SHY leaked in Alice p.{pno}"
                raw_w = _multiset_words(pg.get_text("text"))
                para_w = _multiset_words(joined)
                assert raw_w == para_w, (
                    f"Word mismatch on Alice p.{pno}: missing={dict(raw_w - para_w)} extra={dict(para_w - raw_w)}"
                )
            p18_joined = "\n\n".join(lib_mod._extract_page_elements(doc[17])[1])
            p19_joined = "\n\n".join(lib_mod._extract_page_elements(doc[18])[1])
            assert "be jury,’" in p18_joined
            assert (p18_joined + "\n" + p19_joined).count("be jury") == 1
            # Mouse's tale and poem keep line breaks
            assert "“Fury said to a\nmouse, That he" in p18_joined
            p12_joined = "\n\n".join(lib_mod._extract_page_elements(doc[11])[1])
            assert "“How doth the little crocodile\nImprove his shining tail," in p12_joined

    meta_epub = epub_dir / "metamorphosis_epub2.epub"
    if meta_epub.is_file():
        meta_proxy = epub_reader.ensure_epub_pdf_proxy(meta_epub, data_dir=tmp_path, book_id="meta").proxy_pdf_path
        with fitz.open(meta_proxy) as doc:
            for pno, pg in enumerate(doc, 1):
                _, paras = lib_mod._extract_page_elements(pg)
                joined = "\n\n".join(paras)
                assert not lig_or_shy_re.search(joined), f"Ligature/SHY leaked in Metamorphosis p.{pno}"
                raw_w = _multiset_words(pg.get_text("text"))
                para_w = _multiset_words(joined)
                assert raw_w == para_w, (
                    f"Word mismatch on Metamorphosis p.{pno}: missing={dict(raw_w - para_w)} extra={dict(para_w - raw_w)}"
                )


def test_verse_line_breaks_and_tight_bottom_body_lines(tmp_path: Path):
    """Verse/centered blocks preserve line breaks, prose stays flowed, and tight bottom lines are never dropped."""
    pdf_path = tmp_path / "verse_and_tight_bottom.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page(width=420, height=595)
        # Ordinary prose paragraph at full column width
        _put_line(p1, (36, 60), "Alice sat quietly on the riverbank watching her sister read a long", fontsize=11)
        _put_line(p1, (36, 74), "history book without any pictures or conversations in its pages.", fontsize=11)
        # Indented 4-line verse stanza
        _put_line(p1, (72, 108), "How doth the little crocodile", fontsize=10)
        _put_line(p1, (72, 121), "Improve his shining tail,", fontsize=10)
        _put_line(p1, (72, 134), "And pour the waters of the Nile", fontsize=10)
        _put_line(p1, (72, 147), "On every golden scale!", fontsize=10)
        # Centered 3-line epigraph
        _put_line(p1, (140, 185), "First centered verse line,", fontsize=10)
        _put_line(p1, (150, 198), "Second centered line,", fontsize=10)
        _put_line(p1, (145, 211), "Third line of the stanza.", fontsize=10)
        # Tight bottom lines at y > 90% with normal line spacing (must NOT be stripped as footer!)
        _put_line(p1, (36, 526), "‘I’ll be judge, I’ll", fontsize=11)
        _put_line(p1, (36, 540), "be jury,’", fontsize=11)
        doc.save(pdf_path)

    with fitz.open(pdf_path) as doc:
        _, paras = lib_mod._extract_page_elements(doc[0])
    assert paras[0] == (
        "Alice sat quietly on the riverbank watching her sister read a long "
        "history book without any pictures or conversations in its pages."
    )
    assert paras[1] == (
        "How doth the little crocodile\n"
        "Improve his shining tail,\n"
        "And pour the waters of the Nile\n"
        "On every golden scale!"
    )
    assert paras[2] == "First centered verse line,\nSecond centered line,\nThird line of the stanza."
    assert "be jury,’" in "\n\n".join(paras)


def test_sentence_safe_stops_continues_same_chapter_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """/blocks exposes `continues` on mid-sentence page ends (Latin + Indic danda), same chapter only."""
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    pdf_path = tmp_path / "sentence_stops.pdf"
    with fitz.open() as doc:
        # Page 1: ends mid-sentence (same chapter as page 2)
        p1 = doc.new_page(width=420, height=595)
        p1.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>Down, down, down. There was nothing else to do, so Alice soon began talking again. "
            "“Dinah’ll miss me very much to-night, I should</p>",
        )
        # Page 2: completes page 1's sentence, then ends with a full stop
        p2 = doc.new_page(width=420, height=595)
        p2.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>think!” (Dinah was the cat.) “I hope they’ll remember her saucer of milk at tea-time.”</p>",
        )
        # Page 3 (last page of Chapter 1): ends mid-sentence, must NOT pull from Chapter 2 (page 4)!
        p3 = doc.new_page(width=420, height=595)
        p3.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>This final paragraph of chapter one ends without terminal punctuation on purpose</p>",
        )
        # Page 4 (Chapter 2): ends mid-sentence before an abbreviation sentence on page 5
        p4 = doc.new_page(width=420, height=595)
        p4.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>Chapter two begins cleanly and then breaks right before</p>",
        )
        # Page 5 (Chapter 2): starts with Mr. abbreviation + completes sentence, ends with Indic mid-sentence
        p5 = doc.new_page(width=420, height=595)
        p5.insert_htmlbox(
            fitz.Rect(36, 40, 384, 540),
            "<p>Mr. Bennet spoke softly to the room. Then came a new sentence.</p>",
        )
        doc.set_toc([
            [1, "Chapter 1", 1],
            [1, "Chapter 2", 4],
        ])
        doc.save(pdf_path)

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([tmp_path], sarvam=None, min_pages=4, clear_existing=True))
    monkeypatch.setattr(app_mod, "_store", store)
    client = TestClient(app_mod.app)

    book = client.get("/api/library").json()["books"][0]
    detail = client.get(f"/api/books/{book['id']}").json()
    ch1, ch2 = detail["chapters"][0], detail["chapters"][1]

    # Page 1 ends mid-sentence -> continues returns remainder up to full stop, without altering blocks
    b1 = client.get(f"/api/chapters/{ch1['id']}/blocks?page=1").json()
    assert b1["continues"] == "think!”"
    assert len(b1["blocks"]) == 1
    assert b1["blocks"][0]["idx"] == 0
    assert b1["blocks"][0]["text"].endswith("I should")

    # Page 2 ends with full stop -> no continuation
    b2 = client.get(f"/api/chapters/{ch1['id']}/blocks?page=2").json()
    assert not b2.get("continues")

    # Page 3 is end_page of Chapter 1 -> never pulls across chapter boundary
    b3 = client.get(f"/api/chapters/{ch1['id']}/blocks?page=3").json()
    assert not b3.get("continues")

    # Page 4 -> Page 5 skips abbreviation "Mr." and stops at "room."
    b4 = client.get(f"/api/chapters/{ch2['id']}/blocks?page=4").json()
    assert b4["continues"] == "Mr. Bennet spoke softly to the room."

    # Indic danda and 60-word cap helper checks
    assert (
        lib_mod._first_sentence_remainder("यह वाक्य यहाँ समाप्त होता है। अगला वाक्य यहाँ है।")
        == "यह वाक्य यहाँ समाप्त होता है।"
    )
    long_text = " ".join(f"word{i}" for i in range(90)) + "."
    capped = lib_mod._first_sentence_remainder(long_text, max_words=60)
    assert len(capped.split()) <= 60

    # Real Alice EPUB p.5 -> p.6 stop-page continuation check when available
    alice_epub = Path("/tmp/folio_epub_test/alice_epub3.epub")
    if alice_epub.is_file():
        ing = asyncio.run(store.ingest_uploaded_pdf("alice_epub3.epub", alice_epub.read_bytes(), sarvam=None))
        ab = store.get_book(ing["book"]["id"])
        ch_a1 = next(c for c in ab["chapters"] if c["start_page"] <= 5 <= c["end_page"])
        ba5 = client.get(f"/api/chapters/{ch_a1['id']}/blocks?page=5").json()
        assert ba5["continues"] == "think!”"
