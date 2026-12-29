"""Offline unit, API, spoiler-isolation, and JS contract tests for Tomorrow's Bookmark."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import library as lib_mod
import make_demo_library
import tomorrow


def _build_test_app(*, with_visitor_middleware: bool = False) -> FastAPI:
    tapp = FastAPI()
    if with_visitor_middleware:
        tapp.middleware("http")(app_mod.visitor_session)
    tapp.include_router(tomorrow.router)

    @tapp.get("/api/test-shelf")
    async def test_shelf():
        store = app_mod.get_store()
        if store.count_books() == 0:
            demo = make_demo_library.ensure_demo_library()
            await store.scan_folders([demo], sarvam=None, min_pages=4, max_files=30, clear_existing=False)
        return tomorrow.decorate(store, store.get_library_state())

    return tapp


@pytest.fixture()
def store_and_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("FOLIO_PUBLIC_MODE", raising=False)
    store = lib_mod.LibraryStore(data_dir=tmp_path / "folio_data", memory_dir=tmp_path / "ReadingMemory")
    demo = make_demo_library.ensure_demo_library()
    asyncio.run(store.scan_folders([demo], sarvam=None, min_pages=4, max_files=30, clear_existing=False))
    monkeypatch.setattr(app_mod, "_store", store)
    client = TestClient(_build_test_app())
    return store, client


def _make_marker_book(tmp_path: Path, store: lib_mod.LibraryStore) -> dict:
    """Create a 2-chapter PDF with distinct unique page markers to prove zero-spoiler bounding."""
    folder = tmp_path / "marker_books"
    folder.mkdir(exist_ok=True)
    pdf = folder / "tidal_chronicle.pdf"
    doc = fitz.open()

    def add_pg(title: str, paras: list[str]) -> None:
        pg = doc.new_page(width=595, height=842)
        y = 80
        if title:
            pg.insert_text((64, y), title, fontsize=18, fontname="tibo")
            y += 42
        for para in paras:
            pg.insert_textbox(fitz.Rect(64, y, 530, y + 140), para, fontsize=12, fontname="tiro", lineheight=1.5)
            y += 120

    add_pg("The Tidal Chronicle", ["A short study of estuaries, lanterns, and harbour currents."])
    add_pg("Contents", ["1. The Lantern Pier ...... p. 3", "2. The Slack Tide ...... p. 6"])
    add_pg(
        "1. The Lantern Pier",
        [
            "ALPHA_PAGE_THREE: Mira noticed that the harbour bell rang twice whenever the river gauge dropped below two metres.",
            "She copied the tide table onto a folded slip before the customs launch cleared the breakwater.",
        ],
    )
    add_pg(
        "",
        [
            "BETA_PAGE_FOUR: Old Devraj insisted the north beacon never failed by accident, yet he refused to unlock the copper relay box.",
            "A thin film of salt still clung to the brass hinge, proving someone had opened the cabinet after dusk.",
        ],
    )
    add_pg(
        "",
        [
            "GAMMA_SPOILER_FIVE: At dawn the secret logbook revealed that Devraj himself had dimmed the north beacon to hide the smuggling skiff.",
            "Mira handed the signed ledger to the harbourmaster before the ferry departed.",
        ],
    )
    add_pg(
        "2. The Slack Tide",
        [
            "CHAPTER_TWO_PAGE_SIX: By noon the estuary flattened into grey glass and the outer buoys stopped clanging.",
            "The new apprentice counted only four moorings where six barges had anchored overnight.",
        ],
    )
    add_pg(
        "",
        [
            "CHAPTER_TWO_PAGE_SEVEN: Beneath the jetty steps, an unmarked cedar crate waited just above the high-water line.",
            "Nobody on the quay admitted ordering timber from the southern yards.",
        ],
    )
    doc.set_toc([[1, "1. The Lantern Pier", 3], [1, "2. The Slack Tide", 6]])
    doc.set_metadata({"title": "The Tidal Chronicle", "author": "A. Menon"})
    doc.save(pdf)
    doc.close()

    asyncio.run(store.scan_folders([folder], sarvam=None, min_pages=4, max_files=10, clear_existing=False))
    state = store.get_library_state()
    book = next(b for b in state["books"] if "Tidal Chronicle" in b["title"])
    return store.get_book(book["id"])


def test_lazy_import_does_not_import_app():
    """Importing tomorrow.py must not eagerly import app.py (prevents circular imports)."""
    code = (
        "import sys, tomorrow\n"
        "assert 'app' not in sys.modules, 'tomorrow eagerly imported app'\n"
        "assert hasattr(tomorrow, 'router')\n"
        "assert callable(tomorrow.decorate)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_offline_suggest_never_fabricates_and_grounds_real_source(store_and_client):
    store, client = store_and_client
    state = tomorrow.decorate(store, store.get_library_state())
    rlhf = next(b for b in state["books"] if "Reinforcement Learning" in b["title"])
    assert rlhf["tomorrow"] is None

    book = store.get_book(rlhf["id"])
    ch1 = book["chapters"][0]

    # Offline suggest MUST NOT fabricate an unanswered question, yet still returns real source anchor.
    res = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": ch1["start_page"], "end_page": ch1["start_page"], "language_code": "en-IN"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["available"] is False
    assert body["mode"] == "offline"
    assert body["question"] == ""
    assert body["source_page"] == ch1["start_page"]
    assert isinstance(body["block_idx"], int)
    assert len(body["quote"]) >= 30
    assert body["anchored_to_bookmark"] is False

    # Unrescued 0-text scanned PDF must return empty quote and block_idx=None (no fabrication).
    scan = next(b for b in state["books"] if b["needs_ocr"] and not b["ocr_done"])
    scan_ch = store.get_book(scan["id"])["chapters"][0]
    res_scan = client.post(
        f"/api/chapters/{scan_ch['id']}/tomorrow/suggest",
        json={"start_page": scan_ch["start_page"], "end_page": scan_ch["start_page"]},
    )
    assert res_scan.status_code == 200
    sbody = res_scan.json()
    assert sbody["available"] is False
    assert sbody["question"] == ""
    assert sbody["quote"] == ""
    assert sbody["block_idx"] is None
    assert sbody["source_page"] == scan_ch["start_page"]


def test_strict_spoiler_free_page_bounds_and_grounding(store_and_client, tmp_path, monkeypatch):
    store, client = store_and_client
    book = _make_marker_book(tmp_path, store)
    ch1 = book["chapters"][0]  # pp. 3..5

    seen_prompts: list[str] = []

    class CapturingSarvam:
        async def chat_json(self, http, system_prompt, user_prompt, max_tokens=360):
            seen_prompts.append(user_prompt)
            return {
                "question": "Why did Devraj refuse to unlock the copper relay box after dusk?",
                "quote": "A thin film of salt still clung to the brass hinge, proving someone had opened the cabinet after dusk.",
                "page": 4,
            }

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: CapturingSarvam())

    # Reading ONLY page 4 (start_page=4, end_page=4) must NEVER expose page 3 or spoiler page 5.
    res = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 4, "end_page": 4, "language_code": "en-IN"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["available"] is True
    assert body["mode"] == "live"
    assert "Devraj" in body["question"]
    assert body["source_page"] == 4
    assert body["block_idx"] == 1
    assert "brass hinge" in body["quote"]
    assert len(seen_prompts) == 1
    assert "BETA_PAGE_FOUR" in seen_prompts[0]
    assert "ALPHA_PAGE_THREE" not in seen_prompts[0]
    assert "GAMMA_SPOILER_FIVE" not in seen_prompts[0]
    assert "CHAPTER_TWO_PAGE_SIX" not in seen_prompts[0]

    # Hallucinated or spoiler quote from unread page 5 MUST be rejected (never accepted as live suggestion).
    class SpoilerSarvam:
        async def chat_json(self, http, system_prompt, user_prompt, max_tokens=360):
            return {
                "question": "Why did Devraj hide the smuggling skiff in the secret logbook?",
                "quote": "At dawn the secret logbook revealed that Devraj himself had dimmed the north beacon to hide the smuggling skiff.",
                "page": 5,
            }

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: SpoilerSarvam())
    bad_res = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 3, "end_page": 4},
    )
    assert bad_res.status_code == 200
    assert bad_res.json()["available"] is False
    assert bad_res.json()["question"] == ""

    # Out-of-range page arguments and invalid languages are rejected cleanly.
    assert client.post(f"/api/chapters/{ch1['id']}/tomorrow/suggest", json={"start_page": 5, "end_page": 4}).status_code == 400
    assert client.post(f"/api/chapters/{ch1['id']}/tomorrow/suggest", json={"start_page": 3, "end_page": 6}).status_code == 400
    assert client.post(f"/api/chapters/{ch1['id']}/tomorrow/suggest", json={"start_page": 3, "end_page": 4, "language_code": "xx-YY"}).status_code == 400

    # PUT must NEVER persist a spoiler quote from page 5 when read range is [3..4].
    put = client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "Who opened the copper relay box after dusk?",
            "start_page": 3,
            "end_page": 4,
            "source_page": 4,
            "quote": "At dawn the secret logbook revealed that Devraj himself had dimmed the north beacon.",
            "origin": "user",
        },
    )
    assert put.status_code == 200
    saved = put.json()["tomorrow"]
    assert "smuggling" not in saved["quote"] and "logbook" not in saved["quote"]
    assert saved["source_page"] == 4
    assert "salt" in saved["quote"] or "Devraj" in saved["quote"]


def test_correct_next_page_mid_chapter_finish_and_final_book_guard(store_and_client, tmp_path, monkeypatch):
    store, client = store_and_client
    book = _make_marker_book(tmp_path, store)
    ch1, ch2 = book["chapters"]  # ch1: pp. 3..5, ch2: pp. 6..7

    # 1. Pause mid-chapter on p. 3 (pp. 3..5); finishReading advances progress to p. 4.
    store.save_chapter_progress(ch1["id"], 4)
    put1 = client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "Why does the harbour bell ring twice at two metres?",
            "start_page": 3,
            "end_page": 3,
            "source_page": 3,
            "origin": "user",
        },
    )
    assert put1.status_code == 200
    tm1 = put1.json()["tomorrow"]
    assert tm1["resume_chapter_id"] == ch1["id"]
    assert tm1["resume_page"] == 4
    assert tm1["source_page"] == 3

    # Also verify shelf decoration matches.
    shelf = tomorrow.decorate(store, store.get_library_state())
    b_shelf = next(b for b in shelf["books"] if b["id"] == book["id"])
    assert b_shelf["tomorrow"]["resume_chapter_id"] == ch1["id"]
    assert b_shelf["tomorrow"]["resume_page"] == 4

    # 2. Finish Ch 1 -> resume target MUST jump to Ch 2 start_page (p. 6), not reopen finished Ch 1!
    store.finish_chapter(ch1["id"])
    put2 = client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "What happens after Mira hands the ledger to the harbourmaster?",
            "start_page": 3,
            "end_page": 5,
            "source_page": 5,
            "origin": "user",
        },
    )
    assert put2.status_code == 200
    tm2 = put2.json()["tomorrow"]
    assert tm2["resume_chapter_id"] == ch2["id"]
    assert tm2["resume_page"] == 6

    # 3. Pause midway through the FINAL chapter (Ch 2, p. 6 of pp. 6..7) -> MUST still be allowed!
    store.save_chapter_progress(ch2["id"], 7)
    put3 = client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={
            "chapter_id": ch2["id"],
            "question": "Where did the two missing barges move before noon?",
            "start_page": 6,
            "end_page": 6,
            "source_page": 6,
            "origin": "user",
        },
    )
    assert put3.status_code == 200
    tm3 = put3.json()["tomorrow"]
    assert tm3["resume_chapter_id"] == ch2["id"]
    assert tm3["resume_page"] == 7

    # 4. Complete the FINAL chapter of the book -> suggest MUST NOT call Sarvam, PUT returns 400, decorate hides it.
    sarvam_called = False

    class FailIfCalledSarvam:
        async def chat_json(self, *args, **kwargs):
            nonlocal sarvam_called
            sarvam_called = True
            raise AssertionError("Must not call Sarvam on completed book")

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: FailIfCalledSarvam())
    store.finish_chapter(ch2["id"])

    sug_done = client.post(
        f"/api/chapters/{ch2['id']}/tomorrow/suggest",
        json={"start_page": 6, "end_page": 7},
    )
    assert sug_done.status_code == 200
    assert sug_done.json()["available"] is False
    assert sug_done.json()["mode"] == "completed"
    assert sarvam_called is False

    put_done = client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={
            "chapter_id": ch2["id"],
            "question": "Should this be blocked when book is finished?",
            "start_page": 6,
            "end_page": 7,
        },
    )
    assert put_done.status_code == 400

    shelf_done = tomorrow.decorate(store, store.get_library_state())
    b_done = next(b for b in shelf_done["books"] if b["id"] == book["id"])
    assert b_done["next_chapter_id"] is None
    assert b_done["tomorrow"] is None

    # 5. Undo finish on Ch 2 -> book is unfinished again and persisted bookmark returns with live resume page (p. 7).
    store.reopen_chapter(ch2["id"])
    shelf_reopened = tomorrow.decorate(store, store.get_library_state())
    b_reopened = next(b for b in shelf_reopened["books"] if b["id"] == book["id"])
    assert b_reopened["tomorrow"] is not None
    assert b_reopened["tomorrow"]["resume_chapter_id"] == ch2["id"]
    assert b_reopened["tomorrow"]["resume_page"] == 7


def test_save_answer_replace_clear_and_rescan_persistence(store_and_client):
    store, client = store_and_client
    shelf = store.get_library_state()
    ferry = next(b for b in shelf["books"] if "Last Ferry" in b["title"])
    other = next(b for b in shelf["books"] if "Reinforcement Learning" in b["title"])
    ch1 = store.get_book(ferry["id"])["chapters"][0]
    other_ch = store.get_book(other["id"])["chapters"][0]

    # Cross-book chapter_id is rejected
    bad = client.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={"chapter_id": other_ch["id"], "question": "Does this fail cross-book?"},
    )
    assert bad.status_code == 400

    # Save question
    saved = client.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "Why did the boy ask Babu to go slowly across the river?",
            "start_page": ch1["start_page"],
            "end_page": ch1["start_page"],
            "origin": "user",
        },
    ).json()["tomorrow"]
    assert saved["question"].startswith("Why did the boy")
    assert saved["answer"] == ""
    assert saved["answered_at"] is None
    assert saved["origin"] == "user"

    # Jot answer from memory
    answered = client.patch(
        f"/api/books/{ferry['id']}/tomorrow/answer",
        json={"answer": "He wanted time to watch the dusk lights along the bank."},
    ).json()["tomorrow"]
    assert answered["answer"] == "He wanted time to watch the dusk lights along the bank."
    assert answered["answered_at"] is not None

    # Survives folder rescan cleanly
    demo = make_demo_library.ensure_demo_library()
    asyncio.run(store.scan_folders([demo], sarvam=None, min_pages=4, max_files=30, clear_existing=True))
    after_scan = client.get(f"/api/books/{ferry['id']}/tomorrow").json()["tomorrow"]
    assert after_scan["question"] == saved["question"]
    assert after_scan["answer"] == answered["answer"]

    # Replacing with a NEW question clears the old answer cleanly
    replaced = client.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "What is Leela carrying inside the tin box?",
            "start_page": ch1["start_page"],
            "end_page": ch1["end_page"],
            "origin": "user",
        },
    ).json()["tomorrow"]
    assert replaced["question"] == "What is Leela carrying inside the tin box?"
    assert replaced["answer"] == ""
    assert replaced["answered_at"] is None

    # Explicit answer on PUT (used by public sample cold-restart replay) restores both in one call
    restored = client.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={
            "chapter_id": ch1["id"],
            "question": "What is Leela carrying inside the tin box?",
            "start_page": ch1["start_page"],
            "end_page": ch1["end_page"],
            "origin": "user",
            "answer": "Ticket stubs and spare coins.",
        },
    ).json()["tomorrow"]
    assert restored["answer"] == "Ticket stubs and spare coins."
    assert restored["answered_at"] is not None

    # Clear removes bookmark idempotently; PATCH answer afterwards returns 404
    assert client.delete(f"/api/books/{ferry['id']}/tomorrow").json()["tomorrow"] is None
    assert client.delete(f"/api/books/{ferry['id']}/tomorrow").status_code == 200
    assert client.get(f"/api/books/{ferry['id']}/tomorrow").json()["tomorrow"] is None
    assert client.patch(f"/api/books/{ferry['id']}/tomorrow/answer", json={"answer": "Late note"}).status_code == 404


def test_bookmarked_passage_and_en_in_vs_indic_integration(store_and_client, tmp_path, monkeypatch):
    store, client = store_and_client
    book = _make_marker_book(tmp_path, store)
    ch1 = book["chapters"][0]  # pp. 3..5

    # 1. Bookmark on p. 3 (within read range [3..4]) anchors offline suggest & hints live suggest
    store.bookmark(ch1["id"], 3, 0)
    off = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 3, "end_page": 4, "language_code": "en-IN"},
    ).json()
    assert off["available"] is False
    assert off["anchored_to_bookmark"] is True
    assert off["source_page"] == 3
    assert off["block_idx"] == 0
    assert "ALPHA_PAGE_THREE" in off["quote"]

    # 2. Bookmark on unread p. 5 (outside read range [3..4]) MUST NOT leak!
    store.bookmark(ch1["id"], 5, 0)
    off2 = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 3, "end_page": 4, "language_code": "en-IN"},
    ).json()
    assert off2["anchored_to_bookmark"] is False
    assert off2["source_page"] == 4
    assert "GAMMA_SPOILER_FIVE" not in off2["quote"]

    # 3. Live en-IN skips translate_text; live hi-IN translates question while preserving verbatim source quote
    calls = {"translate": 0, "prompts": []}

    class LangSarvam:
        async def chat_json(self, http, system_prompt, user_prompt, max_tokens=360):
            calls["prompts"].append(user_prompt)
            return {
                "question": "Why did Devraj refuse to unlock the copper relay box?",
                "quote": "BETA_PAGE_FOUR: Old Devraj insisted the north beacon never failed by accident, yet he refused to unlock the copper relay box.",
                "page": 4,
            }

        async def translate_text(self, http, text, target_language_code, source_language_code="en-IN", max_chunks=1):
            calls["translate"] += 1
            return {"translated_text": "देवराज ने कॉपर रिले बॉक्स खोलने से इनकार क्यों किया?", "model": "sarvam-translate:v1"}

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: LangSarvam())

    en_res = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 3, "end_page": 4, "language_code": "en-IN"},
    ).json()
    assert en_res["available"] is True
    assert en_res["language_code"] == "en-IN"
    assert calls["translate"] == 0
    assert "GAMMA_SPOILER_FIVE" not in calls["prompts"][-1]

    hi_res = client.post(
        f"/api/chapters/{ch1['id']}/tomorrow/suggest",
        json={"start_page": 3, "end_page": 4, "language_code": "hi-IN"},
    ).json()
    assert hi_res["available"] is True
    assert hi_res["language_code"] == "hi-IN"
    assert "देवराज" in hi_res["question"]
    assert "copper relay box" in hi_res["quote"]  # Quote stays verbatim for PDF highlighting!
    assert hi_res["source_page"] == 4
    assert hi_res["block_idx"] == 0
    assert calls["translate"] == 1

    # 4. Saving & clearing Tomorrow's Bookmark never clobbers existing bookmarked passage
    store.bookmark(ch1["id"], 3, 0)
    client.put(
        f"/api/books/{book['id']}/tomorrow",
        json={"chapter_id": ch1["id"], "question": "What caused the river gauge drop?", "start_page": 3, "end_page": 4},
    ).raise_for_status()
    shelf = tomorrow.decorate(store, store.get_library_state())
    b = next(x for x in shelf["books"] if x["id"] == book["id"])
    assert b["bookmark"] is not None and b["bookmark"]["page"] == 3
    assert b["tomorrow"] is not None and b["tomorrow"]["source_page"] == 3
    client.delete(f"/api/books/{book['id']}/tomorrow").raise_for_status()
    shelf2 = tomorrow.decorate(store, store.get_library_state())
    b2 = next(x for x in shelf2["books"] if x["id"] == book["id"])
    assert b2["bookmark"] is not None and b2["bookmark"]["page"] == 3
    assert b2["tomorrow"] is None


def test_public_visitors_isolate_tomorrow_bookmarks(tmp_path, monkeypatch):
    monkeypatch.setenv("FOLIO_PUBLIC_MODE", "1")
    monkeypatch.setenv("FOLIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOLIO_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    app_mod._visitor_store.cache_clear()

    tapp = _build_test_app(with_visitor_middleware=True)
    a, b = TestClient(tapp), TestClient(tapp)

    shelf_a = a.get("/api/test-shelf").json()
    shelf_b = b.get("/api/test-shelf").json()
    sid_a = a.cookies["folio_sid"]
    assert sid_a != b.cookies["folio_sid"]

    ferry = next(x for x in shelf_a["books"] if "Last Ferry" in x["title"])
    ch_id = f"{ferry['id']}_c01"
    put = a.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={"chapter_id": ch_id, "question": "Visitor A private question?", "start_page": 3, "end_page": 3},
    )
    assert put.status_code == 200
    assert sid_a not in put.text

    assert a.get(f"/api/books/{ferry['id']}/tomorrow").json()["tomorrow"]["question"] == "Visitor A private question?"
    assert b.get(f"/api/books/{ferry['id']}/tomorrow").json()["tomorrow"] is None
    shelf_b2 = b.get("/api/test-shelf").json()
    ferry_b = next(x for x in shelf_b2["books"] if x["id"] == ferry["id"])
    assert ferry_b["tomorrow"] is None


def test_js_syntax_and_sample_cold_restart_isolation():
    """Verify static/tomorrow.js parses cleanly and restricts localStorage persistence strictly to public demo samples."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    js_path = ROOT / "static" / "tomorrow.js"
    chk = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr

    # Run targeted behavioral checks of tomorrowShelf, _tmRememberSample, and _tmResolveResume in Node VM.
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

const storage = new Map();
const sandbox = {
  console,
  encodeURIComponent,
  AbortController,
  localValue(k, fb){ return storage.has(k) ? JSON.parse(storage.get(k)) : fb; },
  keepLocal(k, v){ storage.set(k, JSON.stringify(v)); return true; },
  esc(s){ return String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;'); },
  cleanChapterTitle(t){ return String(t || '').replace(/^\d+[.\s:\-–]+/, '').trim() || t; },
  icon(k){ return '<svg>' + k + '</svg>'; },
  toast(){},
  render(){},
  openChapter(){},
  api(){ return Promise.resolve({}); },
  $(){ return null; },
  dialog: { open: false, addEventListener(){}, close(){} },
  state: {
    view: 'shelf',
    publicMode: true,
    readLang: 'en-IN',
    lib: {
      public_mode: true,
      live_api_configured: false,
      featured: { pick: { id: 'sample1_c01', book_id: 'sample1', start_page: 3, end_page: 5, last_read_page: 4 } },
      books: [],
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

// 1. Public demo sample persists to localStorage; uploaded non-sample book NEVER writes to localStorage.
const sampleBook = { id: 'sample1', sample: true, next_chapter_id: 'sample1_c01', tomorrow: null };
const uploadedBook = { id: 'upload9', sample: false, next_chapter_id: 'upload9_c01', tomorrow: null };
sandbox.state.lib.books = [sampleBook, uploadedBook];

sandbox._tmSetBookTomorrow('upload9', {
  chapter_id: 'upload9_c01', question: 'Private uploaded question?', start_page: 3, end_page: 3, source_page: 3
});
if(Object.keys(sandbox._tmReadSampleStore()).length !== 0){
  throw new Error('Uploaded non-sample book leaked into localStorage');
}

sandbox._tmSetBookTomorrow('sample1', {
  chapter_id: 'sample1_c01', question: 'Why did the ferry slow down?', start_page: 3, end_page: 3, source_page: 3, answer: 'To watch the lights.'
});
if(!sandbox._tmReadSampleStore().sample1){
  throw new Error('Public demo sample was not cached for cold restart');
}

// 2. Simulate cold restart: server returns sampleBook with tomorrow=null -> tomorrowShelf still renders from sample cache!
sampleBook.tomorrow = null;
const html = sandbox.tomorrowShelf(sampleBook);
if(!html.includes('Why did the ferry slow down?') || !html.includes('To watch the lights.')){
  throw new Error('Cold restart did not hydrate sample tomorrowShelf: ' + html);
}

// 3. Finished book (next_chapter_id=null) NEVER renders tomorrowShelf.
const doneBook = { ...sampleBook, next_chapter_id: null, tomorrow: { question: 'Old?' } };
if(sandbox.tomorrowShelf(doneBook) !== ''){
  throw new Error('Finished book should not render tomorrowShelf');
}

// 4. Recommend view suppresses tomorrowShelf cleanly.
sandbox.state.view = 'recommend';
if(sandbox.tomorrowShelf(sampleBook) !== ''){
  throw new Error('Recommend view should not render tomorrowShelf');
}
sandbox.state.view = 'shelf';

// 5. Resume target chooses exact next page (p. 4 mid-chapter; Ch 2 p. 6 after chapter finish).
const rMid = sandbox._tmResolveResume(sampleBook, { chapter_id: 'sample1_c01', end_page: 3, resume_chapter_id: 'sample1_c01', resume_page: 4 });
if(rMid.chapterId !== 'sample1_c01' || rMid.page !== 4){
  throw new Error('Wrong mid-chapter resume: ' + JSON.stringify(rMid));
}
const ch2Book = { id: 'sample1', sample: true, next_chapter_id: 'sample1_c02' };
sandbox.state.lib.featured.pick = { id: 'sample1_c02', book_id: 'sample1', start_page: 6, end_page: 8, last_read_page: 0 };
const rNext = sandbox._tmResolveResume(ch2Book, { chapter_id: 'sample1_c01', end_page: 5, resume_chapter_id: 'sample1_c02', resume_page: 6 });
if(rNext.chapterId !== 'sample1_c02' || rNext.page !== 6){
  throw new Error('Wrong next-chapter resume: ' + JSON.stringify(rNext));
}

// 6. Race guard: tomorrowEnd aborts/ignores late /suggest when dialog closes or user switches to compose.
let resolveSuggest;
let aborted = false;
sandbox.state.view = 'reader';
sandbox.state.lib.live_api_configured = true;
const readerObj = { book: sampleBook, chapter: { id: 'sample1_c01', start_page: 3, end_page: 5 }, firstPage: 3, page: 3 };
sandbox.state.reader = readerObj;
const closeHandlers = [];
const hostNodes = [];
function makeEl(tag){
  const el = {
    tagName: tag,
    id: '',
    className: '',
    isConnected: true,
    _html: '',
    children: [],
    setAttribute(){},
    remove(){ this.isConnected = false; },
    insertBefore(n){ hostNodes.push(n); return n; },
    appendChild(n){ hostNodes.push(n); return n; },
    querySelector(sel){
      if(sel === '#tomorrowEnd') return hostNodes.find(n => n.id === 'tomorrowEnd' && n.isConnected) || null;
      if(sel === '#tmWriteBtn') return el._writeBtn || null;
      if(sel === '#tmQuestionInput') return el._inp || null;
      return null;
    },
    get innerHTML(){ return this._html; },
    set innerHTML(v){
      this._html = v;
      el._writeBtn = v.includes('id="tmWriteBtn"') ? { onclick: null } : null;
      el._inp = v.includes('id="tmQuestionInput"') ? { value: '', focus(){}, oninput: null, onkeydown: null } : null;
    },
  };
  return el;
}
const readingEndEl = makeEl('div');
readingEndEl.id = 'readingEnd';
sandbox.document = { createElement: makeEl };
sandbox.$ = (s) => s === '#readingEnd' ? readingEndEl : null;
sandbox.dialog = {
  open: true,
  addEventListener(ev, fn){ if(ev === 'close') closeHandlers.push(fn); },
  close(){ this.open = false; closeHandlers.splice(0).forEach(fn => fn()); },
};
sandbox.api = (_url, opts) => new Promise((resolve) => {
  if(opts?.signal) opts.signal.addEventListener('abort', () => { aborted = true; });
  resolveSuggest = resolve;
});

// Case 6a: closing dialog aborts pending suggest and late resolution does NOT mutate detached/closed DOM.
sandbox.tomorrowEnd(readerObj, sampleBook);
const hostA = hostNodes[hostNodes.length - 1];
const beforeCloseHtml = hostA.innerHTML;
sandbox.dialog.close();
if(!aborted) throw new Error('Dialog close did not abort pending /suggest request');
resolveSuggest({ available: true, question: 'Late spoiler-free question?', source_page: 3, quote: 'real' });
Promise.resolve().then(() => {
  if(hostA.innerHTML !== beforeCloseHtml) throw new Error('Late /suggest mutated closed dialog');
  // Case 6b: clicking Write your own while loading prevents late /suggest from clobbering composer.
  sandbox.dialog.open = true;
  sandbox.tomorrowEnd(readerObj, sampleBook);
  const hostB = hostNodes[hostNodes.length - 1];
  hostB.querySelector('#tmWriteBtn').onclick();
  const composeHtml = hostB.innerHTML;
  if(!composeHtml.includes('id="tmQuestionInput"')) throw new Error('Composer did not open');
  resolveSuggest({ available: true, question: 'Late suggestion while typing?', source_page: 3, quote: 'real' });
  return Promise.resolve().then(() => {
    if(hostB.innerHTML !== composeHtml) throw new Error('Late /suggest clobbered active composer');
    console.log('OK');
  });
}).catch(err => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", harness, str(js_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_folder_switch_and_return_preserves_tomorrow_bookmark(store_and_client, tmp_path):
    """Switching folders archives active=0 without wiping tomorrow_bookmarks; returning restores it cleanly."""
    store, client = store_and_client
    shelf = store.get_library_state()
    ferry = next(b for b in shelf["books"] if "Last Ferry" in b["title"])
    ch1 = store.get_book(ferry["id"])["chapters"][0]
    client.put(
        f"/api/books/{ferry['id']}/tomorrow",
        json={"chapter_id": ch1["id"], "question": "Will the lantern stay lit until midnight?", "start_page": 3, "end_page": 3},
    ).raise_for_status()

    other = tmp_path / "other_folder"
    other.mkdir()
    shutil.copy(make_demo_library.ensure_demo_library() / "book.pdf", other)
    asyncio.run(store.scan_folders([other], sarvam=None, min_pages=4, max_files=10, clear_existing=True))
    other_shelf = tomorrow.decorate(store, store.get_library_state())
    assert len(other_shelf["books"]) == 1
    assert other_shelf["books"][0]["tomorrow"] is None

    asyncio.run(store.scan_folders([make_demo_library.ensure_demo_library()], sarvam=None, min_pages=4, max_files=30, clear_existing=True))
    restored = tomorrow.decorate(store, store.get_library_state())
    ferry_back = next(b for b in restored["books"] if b["id"] == ferry["id"])
    assert ferry_back["tomorrow"] is not None
    assert ferry_back["tomorrow"]["question"] == "Will the lantern stay lit until midnight?"
