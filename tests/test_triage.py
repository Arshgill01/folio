"""Comprehensive unit & integration tests for PDF triage, metadata extraction, bucketing,
duplicate/near-duplicate detection, and SarvamClient.triage_batch fusion.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pymupdf as fitz
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import library as lib_mod
import sarvam as sv
import triage as tr
from tests.triage_benchmark import (
    build_benchmark_corpus,
    build_holdout_stress_corpus,
    evaluate_benchmark,
)


def test_metadata_cleaning_and_unicode_safety():
    assert tr.clean_filename_title("Designing_Data_Systems -- 7a9f3c1e8b2d4f0a6c5e1b9d -- Anna's Archive.pdf") == "Designing Data Systems"
    assert tr.clean_filename_title("Der_Stille_Garten_(z-lib.org).pdf") == "Der Stille Garten"
    assert tr.clean_filename_title("pdfcoffee.com_deep_work_compressed (1).pdf") == "deep work"
    assert tr.clean_filename_title("rust_concurrency_guide (2).pdf") == "rust concurrency guide"

    # Junk metadata titles rejected
    for bad in ("main.tex", "Untitled", "Microsoft Word - draft.docx", "9780262048112", "2403.11284", "PII: S0304-4076", "Lecture 4", "OCR Output", "HW04"):
        assert not tr.is_meaningful_meta_title(bad), f"Expected junk title: {bad}"

    # Valid titles accepted (including non-ASCII & short Indic/CJK)
    for good in ("गोदान", "日本語 文法ワークブック N5", "Dune", "Meditations", "Functional Analysis and Operator Theory"):
        assert tr.is_meaningful_meta_title(good), f"Expected valid title: {good}"

    # Unicode-safe smart title-casing preserves Devanagari, acronyms, and mixed case
    assert tr._smart_title_case("गोदान") == "गोदान"
    assert tr._smart_title_case("THE GLASS HARBOR") == "The Glass Harbor"
    assert tr._smart_title_case("OPEN ML COLLECTIVE") == "Open ML Collective"
    assert tr._smart_title_case("LETTERS FROM A STOIC") == "Letters from a Stoic"

    # Author validation rejects OS/tool defaults
    for bad_a in ("Admin", "macbook", "LaTeX user", "CamScanner", "user", "unknown", ""):
        assert not tr.is_meaningful_author(bad_a)
    for good_a in ("Elena Rostova", "प्रेमचंद", "রবীন্দ্রনাথ ঠাকুর", "H. G. Wells", "Dr. Henrik Lindqvist"):
        assert tr.is_meaningful_author(good_a)


def test_full_labeled_benchmark_and_holdout_suites(tmp_path: Path):
    """Run both the 54-PDF main benchmark and 16-PDF unseen holdout stress suite end-to-end."""
    main_dir = tmp_path / "main"
    holdout_dir = tmp_path / "holdout"
    main_labels = build_benchmark_corpus(main_dir)
    holdout_labels = build_holdout_stress_corpus(holdout_dir)

    main_res = asyncio.run(evaluate_benchmark(main_dir, main_labels))
    holdout_res = asyncio.run(evaluate_benchmark(holdout_dir, holdout_labels))

    for name, res in (("main_54", main_res), ("holdout_16", holdout_res)):
        assert res["book_vs_nonbook"]["f1"] >= 0.96, f"{name} book_vs_nonbook errors: {res['book_vs_nonbook']['errors']}"
        assert res["shelf_bucketing"]["accuracy"] >= 0.95, f"{name} shelf errors: {res['shelf_bucketing']['errors']}"
        assert res["cognitive_load"]["accuracy"] >= 0.92, f"{name} load errors: {res['cognitive_load']['errors']}"
        assert res["metadata"]["title_accuracy"] >= 0.95, f"{name} title errors: {res['metadata']['title_errors']}"
        assert res["metadata"]["author_accuracy"] >= 0.95, f"{name} author errors: {res['metadata']['author_errors']}"
        assert res["needs_ocr"]["accuracy"] == 1.0, f"{name} ocr errors: {res['needs_ocr']['errors']}"
        assert res["duplicates"]["fp"] == 0, f"{name} false duplicates: {res['duplicates']['errors']}"
        assert res["duplicates"]["recall"] == 1.0, f"{name} missed duplicates: {res['duplicates']['errors']}"
        assert res["duplicates"]["canonical_correct"] == res["duplicates"]["canonical_total"], f"{name} canonical errors: {res['duplicates']['errors']}"


def test_duplicate_canonical_preserves_existing_reading_progress(tmp_path: Path):
    """If an already-indexed copy has reading progress, it stays canonical even if a cleaner copy appears later."""
    src_dir = tmp_path / "lib"
    src_dir.mkdir()
    doc = fitz.open()
    for i in range(6):
        pg = doc.new_page()
        pg.insert_textbox(
            fitz.Rect(60, 60, 535, 760),
            f"Chapter {i + 1}\n" + ("Attention and deliberate practice shape durable craft over long horizons. " * 18),
            fontsize=11.5,
        )
    doc.set_metadata({"title": "Durable Craft", "author": "M. Sen"})
    copy_a = src_dir / "durable_craft (1).pdf"
    doc.save(copy_a)
    doc.close()

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([src_dir], sarvam=None, min_pages=4, clear_existing=True))
    book_a = store.get_library_state()["books"][0]
    ch_id = store.get_book(book_a["id"])["chapters"][0]["id"]
    store.save_chapter_progress(ch_id, 2)

    # Now add a cleaner filename exact copy later and rescan
    copy_b = src_dir / "durable_craft.pdf"
    shutil.copyfile(copy_a, copy_b)
    now = time.time()
    os.utime(copy_b, (now, now))

    asyncio.run(store.scan_folders([src_dir], sarvam=None, min_pages=4, clear_existing=True))
    state = store.get_library_state()
    assert len(state["books"]) == 1
    assert len(state["duplicates"]) == 1
    # copy_a had reading progress so it remains canonical!
    assert state["books"][0]["filename"] == "durable_craft (1).pdf"
    assert state["duplicates"][0]["filename"] == "durable_craft.pdf"
    assert state["duplicates"][0]["duplicate_of"] == state["books"][0]["id"]


def test_sarvam_triage_batch_enrichment_and_guardrails():
    """Verify SarvamClient.triage_batch handles enriched + minimal probes and fuses structural guards cleanly."""
    captured: list[dict[str, Any]] = []

    class StubClient(sv.SarvamClient):
        async def prism_evaluate(self, http: Any, state: dict[str, Any] | str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
            captured.append({"state": state, "questions": questions})
            return {
                "elapsed_ms": 42,
                "answers": {
                    # 0: Slide deck that Prism mistakenly scored borderline 0.58 -> guard must reject
                    "d0_is_book": {"noul": 0.58},
                    "d0_shelf": {"choice": "cs_ml"},
                    "d0_load": {"score": 2.1},
                    # 1: Portrait zero-text book scan that Prism rejected -> guard must preserve for OCR
                    "d1_is_book": {"noul": 0.22},
                    "d1_shelf": {"choice": "nonbook_noise"},
                    "d1_load": {"score": 1.5},
                    # 2: Scanned invoice 0-text that Prism accepted -> guard must reject
                    "d2_is_book": {"noul": 0.72},
                    "d2_shelf": {"choice": "fiction_narrative"},
                    "d2_load": {"score": 1.5},
                    # 3: Real ISBN book with borderline Prism score 0.38 -> guard must rescue
                    "d3_is_book": {"noul": 0.38},
                    "d3_shelf": {"choice": "philosophy_mind"},
                    "d3_load": {"score": 2.0},
                    # 4: Legacy minimal probe dict (e.g. from rescue_scanned_book) with invalid shelf
                    "d4_is_book": {"noul": 0.91},
                    "d4_shelf": {"choice": "bogus_unknown_shelf"},
                    "d4_load": {"score": 2.4},
                },
            }

    docs = [
        {
            "filename": "lecture04.pdf",
            "title": "Graph Algorithms",
            "pages": 20,
            "avg_chars": 150,
            "body_avg_chars": 150,
            "meta_title": "Deck.pptx",
            "creator": "Microsoft PowerPoint",
            "orientation": "landscape",
            "aspect_ratio": 1.778,
            "median_font_size": 22.0,
            "bullet_ratio": 0.6,
            "front_digest": "Outline\n• Dijkstra\nSlide 2",
            "toc_preview": [],
            "needs_ocr": False,
        },
        {
            "filename": "CamScanner_04_focus_essays.pdf",
            "title": "CamScanner 04 focus essays",
            "pages": 12,
            "avg_chars": 0,
            "body_avg_chars": 0,
            "orientation": "portrait",
            "aspect_ratio": 0.707,
            "front_digest": "",
            "toc_preview": [],
            "needs_ocr": True,
        },
        {
            "filename": "scanned_invoice_2025.pdf",
            "title": "scanned invoice 2025",
            "pages": 5,
            "avg_chars": 0,
            "body_avg_chars": 0,
            "orientation": "portrait",
            "aspect_ratio": 0.707,
            "front_digest": "",
            "toc_preview": [],
            "needs_ocr": True,
        },
        {
            "filename": "craft_book.pdf",
            "title": "Writing Clear Prose",
            "pages": 24,
            "avg_chars": 1400,
            "body_avg_chars": 1400,
            "orientation": "portrait",
            "aspect_ratio": 0.707,
            "front_raw": "ISBN 978-0-521-88912-4\nPublished by Northbridge Press\nChapter 1: Clarity\nChapter 2: Revision",
            "front_digest": "ISBN 978-0-521-88912-4",
            "toc_preview": ["L1 p.4: Chapter 1: Clarity", "L1 p.12: Chapter 2: Revision"],
            "needs_ocr": False,
        },
        {
            # Minimal legacy dict (no orientation/body_avg_chars/needs_ocr)
            "filename": "legacy_book.pdf",
            "pages": 18,
            "avg_chars": 1100,
            "meta_title": "Deep Learning Systems",
            "toc_preview": ["Chapter 1"],
            "front_digest": "Deep learning and neural networks training pipelines.",
        },
    ]

    client = StubClient("test-key")
    res = asyncio.run(client.triage_batch(None, docs))
    assert res["elapsed_ms"] == 42
    items = res["items"]
    assert len(items) == 5

    # Payload includes enriched layout/cues for rich probes and stays valid for minimal probes
    sent_docs = captured[0]["state"]["documents"]
    assert sent_docs[0]["layout"]["orientation"] == "landscape"
    assert "slide_creator" in sent_docs[0]["structural_cues"]
    assert "layout" not in sent_docs[4]

    # Guardrail assertions
    assert items[0]["is_book"] is False and items[0]["shelf"] == "nonbook_noise"
    assert items[1]["is_book"] is True and items[1]["shelf"] == "philosophy_mind"
    assert items[2]["is_book"] is False and items[2]["shelf"] == "nonbook_noise"
    assert items[3]["is_book"] is True and items[3]["shelf"] == "philosophy_mind"
    # Invalid shelf from Prism with high p_book gets sanitized cleanly to valid book shelf
    assert items[4]["is_book"] is True and items[4]["shelf"] == "cs_ml"
