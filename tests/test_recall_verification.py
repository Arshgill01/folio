"""Deterministic tests for bounded, source-grounded Folio memory verification."""
from __future__ import annotations

import asyncio
import sqlite3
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
import sarvam as sv


def _make_long_digital_pdf(path: Path, num_pages: int = 22) -> dict[int, tuple[str, str]]:
    """Create a synthetic single-chapter digital PDF where every page has a unique anchor word and sentence."""
    anchors: dict[int, tuple[str, str]] = {}
    unique_terms = [
        "ALBATROSS", "BAROMETER", "CALIPER", "DOLOMITE", "ESTUARY", "FELDSPAR",
        "GLACIER", "HELIUM", "ISOTOPE", "JUNIPER", "KILOWATT", "LITHIUM",
        "MONSOON", "NEBULA", "OBSIDIAN", "PENDULUM", "QUARTZITE", "RHODIUM",
        "SULFURIC", "TITANIUM", "URANIUM", "VANADIUM", "WOLFRAM", "XENOLITH",
        "YTTRIUM", "ZIRCONIA",
    ]
    with fitz.open() as doc:
        for idx in range(num_pages):
            pno = idx + 1
            term = unique_terms[idx % len(unique_terms)]
            key_sentence = (
                f"Observation {pno} demonstrates that calibrated {term.lower()} sensors prevent drift across long horizons."
            )
            filler = (
                f"Engineers measuring {term.lower()} stability record baseline variance before adjusting feedback loops. "
                * 12
            )
            page = doc.new_page()
            rect = fitz.Rect(54, 60, 540, 760)
            body = f"Page {pno} Field Notes\n\n{key_sentence}\n\n{filler}"
            assert page.insert_textbox(rect, body, fontsize=10.5) > 0
            anchors[pno] = (term.lower(), key_sentence)
        doc.set_toc([[1, "Chapter 1: Long Field Manual", 1]])
        doc.save(path)
    return anchors


def _make_scanned_image_pdf(path: Path, num_pages: int = 18) -> None:
    """Create a synthetic image-only PDF (zero extractable PDF text layer) using rasterized PNG pages."""
    with fitz.open() as tmp:
        pix_bytes_list: list[bytes] = []
        for idx in range(num_pages):
            p = tmp.new_page()
            p.insert_text((72, 100), f"Scanned page {idx + 1}", fontsize=18)
            pix_bytes_list.append(p.get_pixmap(dpi=72).tobytes("png"))
    with fitz.open() as doc:
        for img in pix_bytes_list:
            page = doc.new_page()
            page.insert_image(page.rect, stream=img)
        doc.set_toc([[1, "Chapter 1: Scanned Archive", 1]])
        doc.save(path)


def _make_store_with_pdf(tmp_path: Path, pdf_path: Path) -> tuple[lib_mod.LibraryStore, dict]:
    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([pdf_path.parent], sarvam=None, min_pages=4, clear_existing=True))
    books = store.get_library_state()["books"]
    assert len(books) == 1
    book = store.get_book(books[0]["id"])
    assert book and len(book["chapters"]) >= 1
    return store, book["chapters"][0]


def test_recall_range_validation_and_persistence_via_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    anchors = _make_long_digital_pdf(pdf_dir / "long_manual.pdf", num_pages=22)

    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "long_manual.pdf")
    monkeypatch.setattr(app_mod, "_store", store)
    client = TestClient(app_mod.app)

    # Out-of-bounds and inverted ranges must return 400 and persist nothing
    for bad_range in [
        {"start_page": 0, "end_page": 5},
        {"start_page": 5, "end_page": 99},
        {"start_page": 10, "end_page": 8},
    ]:
        r = client.post(
            "/api/recall",
            json={"chapter_id": ch["id"], "transcript": "Calibrated sensors prevent drift across long horizons.", **bad_range},
        )
        assert r.status_code == 400

    with store._conn() as con:
        assert con.execute("SELECT COUNT(*) FROM recalls").fetchone()[0] == 0

    # Valid sub-range on actual late pages [17, 20] persists start_page/end_page
    term18, _ = anchors[18]
    ok = client.post(
        "/api/recall",
        json={
            "chapter_id": ch["id"],
            "transcript": f"Calibrated {term18} sensors prevent drift and record baseline variance before adjusting feedback loops.",
            "start_page": 17,
            "end_page": 20,
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["start_page"] == 17
    assert body["end_page"] == 20
    assert body["missed"] and 17 <= body["missed"][0]["page"] <= 20
    assert len(body["missed"][0]["rects"]) >= 1

    with store._conn() as con:
        row = con.execute("SELECT start_page, end_page FROM recalls ORDER BY id DESC LIMIT 1").fetchone()
        assert row["start_page"] == 17
        assert row["end_page"] == 20


def test_legacy_db_migration_adds_recall_start_and_end_pages(tmp_path: Path):
    data_dir = tmp_path / "legacy"
    data_dir.mkdir()
    db_path = data_dir / "library.db"
    with sqlite3.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE recalls (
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
                md_path TEXT DEFAULT ''
            )
            """
        )
        con.execute(
            """
            INSERT INTO recalls (
                book_id, chapter_id, created_at, transcript, input_mode,
                depth_score, has_misconception, nailed_json, missed_json, takeaway, next_review_at, md_path
            ) VALUES ('b1', 'b1_c01', '2026-01-01T00:00:00Z', 'Legacy note', 'text', 2.0, 0, '[]', '[]', 'T', '2026-01-02T00:00:00Z', '')
            """
        )

    store = lib_mod.LibraryStore(data_dir=data_dir, memory_dir=tmp_path / "mem")
    with store._conn() as con:
        cols = {row["name"] for row in con.execute("PRAGMA table_info(recalls)").fetchall()}
        assert {"echo_json", "start_page", "end_page"}.issubset(cols)
        row = con.execute("SELECT transcript, start_page, end_page FROM recalls WHERE book_id = 'b1'").fetchone()
        assert row["transcript"] == "Legacy note"
        assert row["start_page"] is None and row["end_page"] is None


def test_no_leakage_in_offline_live_and_transfer(tmp_path: Path):
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    anchors = _make_long_digital_pdf(pdf_dir / "bounded_manual.pdf", num_pages=22)
    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "bounded_manual.pdf")

    term1, sent1 = anchors[1]
    term18, sent18 = anchors[18]
    term22, sent22 = anchors[22]

    # 1. Offline: recalling [1, 4] with ONLY page-18's unique term must NOT match page 18
    off_early = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            f"Only {term18} appears here and nothing else from early pages.",
            sarvam=None,
            start_page=1,
            end_page=4,
        )
    )
    assert off_early["depth_score"] < 1.0
    assert off_early["has_misconception"] is True
    assert off_early["missed"] and 1 <= off_early["missed"][0]["page"] <= 4
    assert term18 not in off_early["missed"][0]["quote"].lower()

    # 2. Offline on late range [17, 20]: must NOT leak page 1 snippet or accept page-1 term
    off_late = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            f"Only {term1} appears here and nothing else from late pages.",
            sarvam=None,
            start_page=17,
            end_page=20,
        )
    )
    assert off_late["depth_score"] < 1.0
    assert off_late["missed"] and 17 <= off_late["missed"][0]["page"] <= 20
    assert term1 not in off_late["missed"][0]["quote"].lower()

    # 3. Live recall on [16, 19]: captures exact excerpts sent to Prism & 105B, and rejects out-of-range missed quote
    captured: dict[str, str] = {}

    class StubRangeSarvam(sv.SarvamClient):
        async def grade_recall(self, http, chapter_excerpt, reader_recall):
            captured["grade_excerpt"] = chapter_excerpt
            return {"depth_score": 2.9, "has_misconception": False, "misconception_prob": 0.05, "elapsed_ms": 5}

        async def recall_delta(self, http, book_title, chapter_title, tagged_pages, reader_recall):
            captured["delta_pages"] = tagged_pages
            return {
                "headline": "You remembered the late calibration rule.",
                "nailed": ["Calibrated sensors"],
                "missed": [
                    # Out-of-range leak from page 1 -> MUST be rejected!
                    {"lead": "Leaked page 1", "point": "Page 1 leak", "quote": sent1, "page": 1},
                    # Valid verbatim quote from page 18 inside [16, 19] -> MUST be kept!
                    {"lead": "Late calibration", "point": "Prevent drift on page 18.", "quote": sent18, "page": 18},
                ],
                "one_line_takeaway": "Calibrated sensors prevent drift.",
                "_elapsed_ms": 8,
            }

        async def generate_transfer_challenge(self, http, book, chapter, item, transcript, source, max_attempts=3):
            captured["transfer_gen_source"] = source
            return {
                "scenario": "A technician skips calibration on a new dial. The dial drifts slowly.",
                "question": "What should they do first?",
                "target_distinction": "Calibrate before adjusting feedback loops.",
                "prior_note_summary": transcript,
            }

        async def grade_transfer_check(self, http, source, prior, target, prompt, answer):
            captured["transfer_grade_source"] = source
            return {"causal_transfer": 3.4, "blindspot_closed": 0.85, "misconception_prob": 0.05}

        async def transfer_reflection(self, http, book, chapter, prior, answer, target, passed, source):
            captured["transfer_reflect_source"] = source
            return {
                "headline": "You caught the missing calibration step",
                "then_summary": prior,
                "now_summary": answer,
                "verdict_note": "Calibrate before adjusting feedback loops.",
            }

    stub = StubRangeSarvam("dummy")
    live_res = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            f"The {term18} readings needed something done to them first.",
            sarvam=stub,
            start_page=16,
            end_page=19,
        )
    )
    for key in ("grade_excerpt", "delta_pages"):
        txt = captured[key].lower()
        assert "[page 16]" in txt and "[page 19]" in txt
        assert term1 not in txt and term22 not in txt
        assert "[page 1]" not in txt and "[page 22]" not in txt

    # Only the in-range page-18 missed item survives; page-1 leak was rejected
    assert len(live_res["missed"]) == 1
    assert live_res["missed"][0]["page"] == 18
    assert live_res["missed"][0]["rects"]

    # 4. Transfer context, challenge generation, and verification stay strictly within [16, 19]
    scoped_ch, rec, item, source = store._transfer_context(ch["id"])
    assert scoped_ch["start_page"] == 16 and scoped_ch["end_page"] == 19
    assert item is not None and item["page"] == 18
    assert term1 not in source.lower() and term22 not in source.lower()
    assert term18 in source.lower()

    task = asyncio.run(store.build_transfer_challenge(ch["id"], sarvam=stub))
    assert task["available"] is True
    verify = asyncio.run(
        store.verify_transfer_challenge(
            ch["id"], task, "Calibrate the dial first before adjusting the feedback loop.", sarvam=stub
        )
    )
    assert verify["passed"] is True
    for key in ("transfer_gen_source", "transfer_grade_source", "transfer_reflect_source"):
        s = captured[key].lower()
        assert term1 not in s and term22 not in s
        assert term18 in s


def test_late_pages_included_within_model_budget_and_groundable(tmp_path: Path):
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    anchors = _make_long_digital_pdf(pdf_dir / "very_long.pdf", num_pages=26)
    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "very_long.pdf")
    full_ch = store.get_chapter(ch["id"])
    assert full_ch is not None and full_ch["end_page"] == 26

    tagged = store.extract_chapter_text_tagged(full_ch, max_pages=10)
    # Entire excerpt fits inside Sarvam's 4,800-char prompt slice AND includes actual final page 26!
    assert len(tagged) <= 4850
    assert "[Page 1]" in tagged
    assert "[Page 26]" in tagged
    term26, sent26 = anchors[26]
    assert term26 in tagged.lower()

    # Grounding works on late page 25 even beyond the old 12-page cutoff (and even with wrong claimed_page)
    _, sent25 = anchors[25]
    gq, gp, rects, fy = store._ground_quote_and_page(full_ch, sent25, 25)
    assert gp == 25 and sent25 in gq and len(rects) >= 1 and fy > 0
    gq2, gp2, rects2, _ = store._ground_quote_and_page(full_ch, sent25, 1)
    assert gp2 == 25 and sent25 in gq2 and len(rects2) >= 1


def test_reject_invented_and_scrambled_quote_highlighting(tmp_path: Path):
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    anchors = _make_long_digital_pdf(pdf_dir / "grounding.pdf", num_pages=6)
    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "grounding.pdf")
    full_ch = store.get_chapter(ch["id"])
    assert full_ch is not None
    _, sent3 = anchors[3]

    # 1. Genuine verbatim quote -> accepted with tight highlight rects
    gq, gp, rects, _ = store._ground_quote_and_page(full_ch, sent3, 3)
    assert gp == 3 and sent3 in gq and len(rects) >= 1

    # 2. Completely fabricated sentence -> rejected
    assert store._ground_quote_and_page(full_ch, "Quantum penguins assemble submarines underwater.", 3)[:3] == ("", 3, [])

    # 3. Keyword-stuffed partial-overlap invented quote (~55% shared words, previously accepted by >= 0.45 bug!) -> rejected
    fake_partial = (
        "Observation 3 proves that uncalibrated caliper sensors accelerate runaway explosions in orbital rockets."
    )
    assert store._ground_quote_and_page(full_ch, fake_partial, 3)[:3] == ("", 3, [])

    # 4. Scrambled / meaning-reversed quote reusing nearly the same words -> rejected
    scrambled = "Drift prevents long calibrated caliper horizons across sensors that observation 3 demonstrates."
    assert store._ground_quote_and_page(full_ch, scrambled, 3)[:3] == ("", 3, [])

    # 4b. Single-word domain/number substitution or polarity flip -> rejected
    wrong_noun = sent3.replace("caliper", "barometer")
    wrong_polarity = sent3.replace("prevent drift", "never prevent drift")
    assert store._ground_quote_and_page(full_ch, wrong_noun, 3)[:3] == ("", 3, [])
    assert store._ground_quote_and_page(full_ch, wrong_polarity, 3)[:3] == ("", 3, [])

    # 5. Live recall drops invented missed item and keeps only verified one
    class MixedQuoteSarvam(sv.SarvamClient):
        async def grade_recall(self, http, chapter_excerpt, reader_recall):
            return {"depth_score": 2.5, "has_misconception": False, "misconception_prob": 0.1, "elapsed_ms": 4}

        async def recall_delta(self, http, book_title, chapter_title, tagged_pages, reader_recall):
            return {
                "headline": "You remembered the sensor rule.",
                "nailed": ["Sensor calibration"],
                "missed": [
                    {"lead": "Invented", "point": "Made up claim", "quote": fake_partial, "page": 3},
                    {"lead": "Real", "point": "Actual drift rule", "quote": sent3, "page": 3},
                ],
                "one_line_takeaway": "Calibrate sensors.",
                "_elapsed_ms": 5,
            }

    res = asyncio.run(
        store.evaluate_recall(
            full_ch["id"],
            "Calibrated caliper sensors prevent drift and record baseline variance.",
            sarvam=MixedQuoteSarvam("dummy"),
        )
    )
    assert len(res["missed"]) == 1
    assert res["missed"][0]["lead"] == "Real"
    assert res["missed"][0]["page"] == 3
    assert len(res["missed"][0]["rects"]) >= 1

    # 6. One wrong detail in a good note is not "missed the chapter"
    class OneSlipSarvam(MixedQuoteSarvam):
        async def grade_recall(self, http, chapter_excerpt, reader_recall):
            return {"depth_score": 2.0, "has_misconception": True, "misconception_prob": 0.7, "elapsed_ms": 4}

        async def recall_delta(self, *args):
            return {**await super().recall_delta(*args), "nailed": [],
                    "headline": "This note missed the chapter's core topic."}

    res = asyncio.run(store.evaluate_recall(full_ch["id"], "Calibrated sensors cause drift.", sarvam=OneSlipSarvam("dummy")))
    assert res["headline"] == "Much of this is right. One detail is different on the page."
    assert len(res["missed"]) == 1


def test_scanned_ocr_late_pages_lazy_parse_and_offline_honesty(tmp_path: Path):
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    _make_scanned_image_pdf(pdf_dir / "scanned_archive.pdf", num_pages=18)
    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "scanned_archive.pdf")

    # 1. Offline recall on un-OCRed scanned pages raises ValueError (no fake 0.25 off-topic score!)
    with pytest.raises(ValueError, match="No readable text"):
        asyncio.run(
            store.evaluate_recall(
                ch["id"],
                "I read the scanned chapter carefully and summarized its argument.",
                sarvam=None,
                start_page=15,
                end_page=18,
            )
        )

    # 2. Placeholder reflow_md must be ignored (not treated as real OCR words)
    with store._conn() as con:
        con.execute(
            "UPDATE chapters SET reflow_md = ? WHERE id = ?",
            ("_Scanned page — configure SARVAM_API_KEY to reflow via Document AI._", ch["id"]),
        )
    with pytest.raises(ValueError, match="No readable text"):
        asyncio.run(
            store.evaluate_recall(
                ch["id"],
                "Scanned document configure reflow API key.",
                sarvam=None,
                start_page=15,
                end_page=18,
            )
        )

    # 3. Live OCR slices ONLY requested late pages [15..18], verifies OCR quote with rects=[], rejects invented OCR quote
    ocr_calls: list[int] = []
    ocr_p18_quote = "Thermal inertia delays temperature collapse across insulated masonry walls overnight."

    class StubOCRSarvam(sv.SarvamClient):
        async def parse_pdf_slice(self, http, pdf_bytes, filename="slice.pdf", language="en-IN"):
            with fitz.open(stream=pdf_bytes, filetype="pdf") as sliced:
                ocr_calls.append(len(sliced))
            return {
                "pages": [
                    "Page fifteen explains passive airflow channels beneath stone floors.",
                    "Page sixteen compares clay plaster thickness across dry summers.",
                    "Page seventeen measures nocturnal radiative cooling on flat roofs.",
                    f"{ocr_p18_quote} Builders avoid thin uninsulated glazing on western facades.",
                ],
                "markdown": "",
                "elapsed_s": 0.1,
            }

        async def grade_recall(self, http, chapter_excerpt, reader_recall):
            assert "[Page 15]" in chapter_excerpt and "[Page 18]" in chapter_excerpt
            assert "[Page 1]" not in chapter_excerpt
            return {"depth_score": 2.8, "has_misconception": False, "misconception_prob": 0.05, "elapsed_ms": 5}

        async def recall_delta(self, http, book_title, chapter_title, tagged_pages, reader_recall):
            return {
                "headline": "You remembered passive airflow and cooling.",
                "nailed": ["Passive airflow"],
                "missed": [
                    {"lead": "Invented OCR", "point": "Fake claim", "quote": "Steel turbines generate wind inside clay plaster.", "page": 18},
                    {"lead": "Thermal inertia", "point": "Masonry walls retain heat overnight.", "quote": ocr_p18_quote, "page": 18},
                ],
                "one_line_takeaway": "Masonry thermal mass buffers overnight cooling.",
                "_elapsed_ms": 6,
            }

    res = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            "Passive airflow channels and nocturnal radiative cooling regulate masonry temperatures.",
            sarvam=StubOCRSarvam("dummy"),
            start_page=15,
            end_page=18,
        )
    )
    assert ocr_calls == [4]  # ONLY pages 15..18 sent to Document AI!
    assert len(res["missed"]) == 1
    assert res["missed"][0]["page"] == 18
    assert res["missed"][0]["quote"] == ocr_p18_quote
    assert res["missed"][0]["rects"] == []  # Never fabricate PDF highlight boxes on image-only scan!

    # Transfer context preserves verified OCR quote AND stays strictly in [15, 18]
    scoped_ch, _, item, source = store._transfer_context(ch["id"])
    assert scoped_ch["start_page"] == 15 and scoped_ch["end_page"] == 18
    assert item is not None and item["quote"] == ocr_p18_quote
    assert ocr_p18_quote in source

    # 4. Page-count mismatch from Document AI must raise SarvamAPIError (never misalign pages!)
    class MismatchedOCRSarvam(sv.SarvamClient):
        async def parse_pdf_slice(self, http, pdf_bytes, filename="slice.pdf", language="en-IN"):
            return {"pages": ["Only one page returned for a 3-page slice."], "markdown": "", "elapsed_s": 0.1}

    with pytest.raises(sv.SarvamAPIError, match="Could not match scanned text"):
        asyncio.run(
            store.evaluate_recall(
                ch["id"],
                "Early scanned pages describe foundation drainage.",
                sarvam=MismatchedOCRSarvam("dummy"),
                start_page=1,
                end_page=3,
            )
        )


def test_offline_recall_fixes_false_confidence_and_handles_cross_script(tmp_path: Path):
    pdf_dir = tmp_path / "books"
    pdf_dir.mkdir()
    anchors = _make_long_digital_pdf(pdf_dir / "honest_offline.pdf", num_pages=6)
    store, ch = _make_store_with_pdf(tmp_path, pdf_dir / "honest_offline.pdf")

    # 1. Generic English filler must NOT get positive score or mastery praise
    filler = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            "I think this chapter says something really important about how things work here and there because people always make choices.",
            sarvam=None,
        )
    )
    assert filler["depth_score"] < 1.0
    assert filler["has_misconception"] is True
    assert filler["nailed"] == []
    assert filler["next_review_days"] == 1
    assert "missed" in filler["headline"].lower()

    # 2. Contradictory buzzword-heavy recall offline must NOT claim mastery or push FSRS out 4-14 days
    t1, _ = anchors[1]
    t2, _ = anchors[2]
    contradiction = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            f"Calibrated {t1} and {t2} sensors never prevent drift and engineers completely ignore baseline variance and feedback loops.",
            sarvam=None,
        )
    )
    assert contradiction["nailed"] == []
    assert contradiction["depth_score"] < 1.5
    assert contradiction["next_review_days"] == 1
    assert "core idea" not in contradiction["headline"].lower()
    assert "cannot verify" in contradiction["headline"].lower()

    # 3. Cross-script recall (Hindi Devanagari against English PDF) must NOT falsely accuse reader of missing the chapter
    hindi = asyncio.run(
        store.evaluate_recall(
            ch["id"],
            "यह अध्याय बताता है कि कैलिब्रेटेड सेंसर लंबे समय में विचलन को कैसे रोकते हैं।",
            sarvam=None,
        )
    )
    assert hindi["depth_score"] == 1.0
    assert hindi["has_misconception"] is False
    assert hindi["nailed"] == []
    assert hindi["next_review_days"] == 1
    assert "languages" in hindi["headline"].lower()


def test_paired_column_extraction_preserves_column_reading_order(tmp_path: Path):
    pdf_path = tmp_path / "two_col.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_textbox(
            fitz.Rect(40, 80, 270, 320),
            "Left column sentence one explains how thermal buffers stabilize pressure across shifts. "
            "Left column sentence two keeps the valve closed during warm startup.",
            fontsize=11,
        )
        page.insert_textbox(
            fitz.Rect(320, 80, 550, 320),
            "Right column sentence three warns against opening bypass lines before equilibrium. "
            "Right column sentence four verifies gauge readings twice.",
            fontsize=11,
        )
        doc.save(pdf_path)

    with fitz.open(pdf_path) as doc:
        text = rv.extract_page_text(doc[0])
    assert text.index("Left column sentence two") < text.index("Right column sentence three")
    assert "thermal buffers stabilize pressure across shifts." in text
