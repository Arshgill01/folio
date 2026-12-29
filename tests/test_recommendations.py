"""Tests for chapter & sitting recommendations: page fitting, resume, pace, progression, topics, mood, exclusions, and Prism."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import httpx
import pymupdf as fitz
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import library as lib_mod
import make_demo_library
import ranking as rk
import sarvam as sv


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> lib_mod.LibraryStore:
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    return lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")


@pytest.fixture()
def demo_store(store: lib_mod.LibraryStore) -> lib_mod.LibraryStore:
    demo_dir = make_demo_library.ensure_demo_library()
    asyncio.run(store.scan_folders([demo_dir], sarvam=None, min_pages=4, max_files=30, clear_existing=False))
    return store


def _make_book(
    folder: Path,
    page_word_counts: list[int],
    *,
    title: str = "Storage Engines",
    author: str = "A. Systems",
    chapters: list[tuple[str, int, str]] | None = None,
) -> Path:
    """Create a synthetic PDF with exact word counts per body page (body starts at page 3)."""
    path = folder / f"{title.lower().replace(' ', '_')}.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page()
        p1.insert_text((45, 90), title, fontsize=20)
        p2 = doc.new_page()
        p2.insert_text((45, 90), "Contents", fontsize=16)

        ch_by_body_idx: dict[int, tuple[str, str]] = {}
        if chapters:
            for ch_title, start_pg, lead in chapters:
                ch_by_body_idx[start_pg - 3] = (ch_title, lead)

        for idx, count in enumerate(page_word_counts):
            page = doc.new_page()
            if count > 0:
                prefix_words: list[str] = []
                if idx in ch_by_body_idx:
                    ct, lead = ch_by_body_idx[idx]
                    prefix_words = (ct + " " + lead).split()
                filler = ["concept"] * max(0, count - len(prefix_words))
                text = " ".join((prefix_words + filler)[:count])
                assert page.insert_textbox((32, 32, 563, 810), text, fontsize=7.2) >= 0
            else:
                page.draw_rect((50, 50, 545, 790), fill=(0.95, 0.94, 0.91))

        if chapters:
            doc.set_toc([[1, ct, sp] for ct, sp, _ in chapters])
        else:
            doc.set_toc([[1, title, 3]])
        doc.set_metadata({"title": title, "author": author})
        doc.save(path)
    return path


def _rec(store: lib_mod.LibraryStore, intent: str, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(store.recommend_chapters(intent, **kwargs))


def test_consecutive_page_sitting_fits_budget_and_preserves_chapter_bounds(tmp_path: Path, store: lib_mod.LibraryStore):
    _make_book(tmp_path, [330] * 40, title="Storage Engines")
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))

    res = _rec(store, "storage", max_minutes=10)
    assert res["mode"] == "offline"
    assert res["max_minutes"] == 10
    assert res["reason"] is None
    pick = res["picks"][0]
    assert (pick["chapter_start_page"], pick["chapter_end_page"]) == (3, 42)
    assert (pick["start_page"], pick["end_page"], pick["est_min"]) == (3, 8, 9)
    assert "book_path" not in pick
    assert not any(k.startswith("_") for k in pick)
    assert isinstance(pick["reason"], str) and "6 consecutive pages" in pick["reason"]

    res12 = _rec(store, "12-minute session on storage")
    pick12 = res12["picks"][0]
    assert res12["max_minutes"] == 12
    assert (pick12["start_page"], pick12["end_page"], pick12["est_min"]) == (3, 10, 12)


def test_resume_from_unfinished_position_tail_and_completed_review_reset(tmp_path: Path, store: lib_mod.LibraryStore):
    _make_book(tmp_path, [330] * 40, title="Storage Engines")
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))
    book = store.get_library_state()["books"][0]
    ch = store.get_book(book["id"])["chapters"][0]

    # Mid-chapter resume at page 15
    store.save_chapter_progress(ch["id"], 15)
    pick = _rec(store, "9 min on storage")["picks"][0]
    assert (pick["last_read_page"], pick["start_page"], pick["end_page"], pick["est_min"]) == (15, 15, 20, 9)
    assert (pick["chapter_start_page"], pick["chapter_end_page"]) == (3, 42)
    assert "Resumes Ch. 1 from p. 15" in pick["reason"]

    # Tail resume near end of chapter (pp. 41-42)
    store.save_chapter_progress(ch["id"], 41)
    for query in ("15 min", "storage"):
        tail = _rec(store, query)["picks"][0]
        assert (tail["start_page"], tail["end_page"], tail["est_min"]) == (41, 42, 3)
        assert "finishes chapter" in tail["reason"]

    # Explicit review of a completed chapter resets sitting start to chapter_start_page (not stuck at p. 42)
    with store._conn() as con:
        con.execute("UPDATE chapters SET completed_at = '2026-03-01', last_read_page = 42 WHERE id = ?", (ch["id"],))
    rev = _rec(store, "Review storage", max_minutes=6)["picks"][0]
    assert (rev["start_page"], rev["end_page"], rev["est_min"]) == (3, 6, 6)
    assert "Revisits completed Ch. 1" in rev["reason"]


def test_wpm_pace_kwarg_scan_fallback_and_honest_no_fit(tmp_path: Path, store: lib_mod.LibraryStore):
    _make_book(tmp_path, [330] * 20, title="Storage Engines")
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))

    slow = _rec(store, "storage", max_minutes=6, wpm=110)["picks"][0]
    default_pace = _rec(store, "storage", max_minutes=6, wpm=220)["picks"][0]
    fast = _rec(store, "storage", max_minutes=6, wpm=330)["picks"][0]

    assert (slow["start_page"], slow["end_page"], slow["est_min"]) == (3, 4, 6)
    assert "110 wpm" in slow["reason"]
    assert (default_pace["start_page"], default_pace["end_page"], default_pace["est_min"]) == (3, 6, 6)
    assert "wpm" not in default_pace["reason"]
    assert (fast["start_page"], fast["end_page"], fast["est_min"]) == (3, 8, 6)
    assert "330 wpm" in fast["reason"]

    # Dense pages (700 words/page > 2 min at 220 wpm): honest no-fit and zero Sarvam network calls
    dense_dir = tmp_path / "dense"
    dense_dir.mkdir()
    _make_book(dense_dir, [700] * 8, title="Dense Monograph")
    dense_store = lib_mod.LibraryStore(data_dir=tmp_path / "d_data", memory_dir=tmp_path / "d_mem")
    asyncio.run(dense_store.scan_folders([dense_dir], min_pages=4))
    for mins in (0, 2):
        empty = _rec(dense_store, "monograph", sarvam=object(), max_minutes=mins)
        assert empty["picks"] == []
        assert empty["mode"] == "empty"
        assert empty["reason"] and str(mins) in empty["reason"]

    # Scanned 0-text fallback (90s = 1.5 min per page regardless of wpm)
    scan_dir = tmp_path / "scanned"
    scan_dir.mkdir()
    _make_book(scan_dir, [0] * 12, title="Archival Scan")
    scan_store = lib_mod.LibraryStore(data_dir=tmp_path / "s_data", memory_dir=tmp_path / "s_mem")
    asyncio.run(scan_store.scan_folders([scan_dir], min_pages=4))
    for pace in (100, 220, 450):
        fit6 = _rec(scan_store, "6 min", wpm=pace)["picks"][0]
        assert fit6["end_page"] - fit6["start_page"] == 3
        assert fit6["est_min"] == 6
        no_fit1 = _rec(scan_store, "1 min", wpm=pace)
        assert no_fit1["picks"] == [] and "1 min" in no_fit1["reason"]


def test_progression_avoids_random_chapter_drop_and_advances_sequentially(tmp_path: Path, store: lib_mod.LibraryStore):
    chapters = [
        ("1. Foundations of Storage", 3, "Write-ahead logs and durable disk pages."),
        ("2. B-Tree Page Splits", 7, "Slotted pages and predictable point lookups."),
        ("3. LSM Compaction", 11, "Sorted string tables merged sequentially in background."),
        ("4. Snapshot Isolation", 15, "Multi-version concurrency control without read locks."),
        ("5. Distributed Consensus & Raft", 19, "Quorum leader election and replicated state machines."),
    ]
    _make_book(tmp_path, [240] * 20, title="Distributed Storage Systems", chapters=chapters)
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))
    book = store.get_library_state()["books"][0]
    chs = store.get_book(book["id"])["chapters"]

    # 1. Fresh untouched book -> broad & book-title queries start at Ch 1 (never drop into Ch 2..5)
    for q in ("15 min on Distributed Storage Systems", "15 minutes technical reading", "10 min"):
        top = _rec(store, q)["picks"][0]
        assert top["id"] == chs[0]["id"]
        assert "Starts book at Ch. 1" in top["reason"]

    # 2. Specific chapter subtopic overrides opener prior cleanly -> jumps to Ch 5 for Raft consensus
    raft = _rec(store, "10 min on Raft leader election and consensus")["picks"][0]
    assert raft["id"] == chs[4]["id"]

    # 3. Complete Ch 1 -> book-level query advances sequentially to Ch 2 (not Ch 3..5)
    with store._conn() as con:
        con.execute("UPDATE chapters SET completed_at = '2026-03-01', last_read_page = 6 WHERE id = ?", (chs[0]["id"],))
    seq = _rec(store, "15 min on Distributed Storage Systems")["picks"][0]
    assert seq["id"] == chs[1]["id"]
    assert "Next unread chapter (Ch. 2)" in seq["reason"]

    # 4. Mid-chapter progress in Ch 3 (page 13) -> resumes Ch 3 from page 13
    with store._conn() as con:
        con.execute("UPDATE chapters SET completed_at = '2026-03-02', last_read_page = 10 WHERE id = ?", (chs[1]["id"],))
    store.save_chapter_progress(chs[2]["id"], 13)
    resumed = _rec(store, "continue reading Distributed Storage, 5 min")["picks"][0]
    assert resumed["id"] == chs[2]["id"]
    assert resumed["start_page"] == 13
    assert "Resumes Ch. 3 from p. 13" in resumed["reason"]


def test_topics_mood_exclusions_and_negation_guards(demo_store: lib_mod.LibraryStore):
    # Explicit topic > mood
    rlhf_pick = _rec(demo_store, "Tired, 20 min on RLHF and reward hacking")
    assert rlhf_pick["max_minutes"] == 20
    assert "Reward Hacking" in rlhf_pick["picks"][0]["title"]
    assert rlhf_pick["picks"][0]["idx"] == 2

    # Light mood -> low cognitive load frontier chapter (even if a dense book was opened!)
    books = demo_store.get_library_state()["books"]
    rlhf_book = next(b for b in books if "Reinforcement Learning" in b["title"])
    rlhf_ch1 = demo_store.get_book(rlhf_book["id"])["chapters"][0]
    demo_store.save_chapter_progress(rlhf_ch1["id"], rlhf_ch1["start_page"])

    light_pick = _rec(demo_store, "Exhausted and sleepy, 15 min, something light to unwind")["picks"][0]
    assert light_pick["cognitive_load"] <= 1.5
    assert light_pick["idx"] == 1

    # Deep mood -> substantive technical book
    deep_pick = _rec(demo_store, "Sharp morning focus, 20 min deep rigorous technical session, nothing light")["picks"][0]
    assert deep_pick["cognitive_load"] >= 2.0

    # Multilingual / author / morphological stem matching
    de_pick = _rec(demo_store, "10 minutes of German practice")["picks"][0]
    assert "Kurze Geschichten" in de_pick["book_title"] and de_pick["idx"] == 1

    ma_pick = _rec(demo_store, "15 minutes of Marcus Aurelius")["picks"][0]
    assert "Meditations" in ma_pick["book_title"] and ma_pick["idx"] == 1

    idem_pick = _rec(demo_store, "10 minutes on idempotency and hedged reads")["picks"][0]
    assert "Predictable Systems" in idem_pick["book_title"] and idem_pick["idx"] == 1

    # Exclusions: negative topic, book, shelf
    no_ml = _rec(demo_store, "15 min CS systems read, no ML and no RLHF")["picks"]
    assert no_ml and all("Reinforcement Learning" not in p["book_title"] for p in no_ml)
    assert "Predictable Systems" in no_ml[0]["book_title"]

    no_de = _rec(demo_store, "15 min light reading, not German")["picks"]
    assert no_de and all(p["shelf"] != "languages" for p in no_de)

    no_med = _rec(demo_store, "15 min philosophy or craft, anything except Meditations")["picks"]
    assert no_med and all("Meditations" not in p["book_title"] for p in no_med)
    assert "Shipping Small" in no_med[0]["book_title"]

    # Negation safety guards (verbatim titles, "how to avoid", conversational "no idea" / "not sure")
    guard1 = _rec(demo_store, "12 min on waking up and avoiding distraction")["picks"][0]
    assert "Meditations" in guard1["book_title"] and guard1["idx"] == 1

    guard2 = _rec(demo_store, "15 min on how to avoid reward hacking in RLHF")["picks"][0]
    assert "Reward Hacking" in guard2["title"]

    guard3 = _rec(demo_store, "I have no idea what to read, not sure, 15 min")["picks"]
    assert len(guard3) >= 1


def test_total_exclusion_returns_honest_empty_reason(tmp_path: Path, store: lib_mod.LibraryStore):
    _make_book(tmp_path, [250] * 6, title="Storage Engines")
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))
    res = _rec(store, "15 min, anything except storage")
    assert res["picks"] == []
    assert res["mode"] == "empty"
    assert res["reason"] and "exclusion" in res["reason"].lower()


def test_prism_pre_fit_calibration_deep_pool_and_outage_fallback(tmp_path: Path, store: lib_mod.LibraryStore, monkeypatch: pytest.MonkeyPatch):
    # 1. Variable density [110, 660, 110] words: 3-min budget stops before dense page 2 -> only p. 3 fits
    _make_book(tmp_path, [110, 660, 110], title="Variable Density")
    _make_book(tmp_path, [330] * 10, title="Steady Systems")
    asyncio.run(store.scan_folders([tmp_path], min_pages=4))

    class StubPrism:
        async def rank_chapters(self, http: httpx.AsyncClient, intent: str, candidates: list[dict[str, Any]]):
            assert len(candidates) == 2
            assert all(c["est_min"] <= 3 and "book_path" not in c for c in candidates)
            target = next(c for c in candidates if c["book_title"] == "Variable Density")
            return {"ranked": [(target["id"], 0.91)]}

        async def chapter_hook(self, http: httpx.AsyncClient, book_title: str, chapter_title: str, snippet: str):
            return "Why does one dense page reshape your whole sitting?"

    for client in (None, StubPrism()):
        res = _rec(store, "3 min on variable density", sarvam=client)
        pick = res["picks"][0]
        assert (pick["start_page"], pick["end_page"], pick["est_min"]) == (3, 3, 1)
        assert (pick["chapter_start_page"], pick["chapter_end_page"]) == (3, 5)
        assert pick["reason"]
        if client:
            assert res["mode"] == "live"
            assert "dense page" in pick["hook"]

    # 2. Real SarvamClient.rank_chapters progression calibration & semantic preservation
    sv_client = sv.SarvamClient("test-key")
    cands = [
        {
            "id": "b1_c01", "book_id": "b1", "idx": 1, "book_title": "Meditations",
            "title": "Book II: Waking Up", "shelf": "philosophy_mind", "cognitive_load": 1.3,
            "start_page": 3, "end_page": 4, "chapter_start_page": 3, "chapter_end_page": 4,
            "est_min": 3, "snippet": "Begin the morning.", "last_read_page": 0, "completed_at": None,
        },
        {
            "id": "b1_c02", "book_id": "b1", "idx": 2, "book_title": "Meditations",
            "title": "Book IV: Inner Citadel", "shelf": "philosophy_mind", "cognitive_load": 1.3,
            "start_page": 5, "end_page": 6, "chapter_start_page": 5, "chapter_end_page": 6,
            "est_min": 3, "snippet": "Seek tranquility and do less.", "last_read_page": 0, "completed_at": None,
        },
    ]
    seen_prism: list[tuple[Any, Any]] = []

    async def fake_near_tie(http, state, questions):
        seen_prism.append((state, questions))
        # Near-tie slightly favoring Ch 2 on a book-level query -> progression prior must start reader at Ch 1!
        return {"answers": {"best_chapter": {"probabilities": {"b1_c01": 0.46, "b1_c02": 0.54}}}, "elapsed_ms": 9}

    sv_client.prism_evaluate = fake_near_tie  # type: ignore[method-assign]
    near_res = asyncio.run(sv_client.rank_chapters(None, "15 min on Meditations", cands))  # type: ignore[arg-type]
    assert near_res["ranked"][0][0] == "b1_c01"
    assert "[BOOK START Ch.1]" in seen_prism[0][1]["best_chapter"]["criteria"]["b1_c01"]
    assert "[LATER Ch.2" in seen_prism[0][1]["best_chapter"]["criteria"]["b1_c02"]

    async def fake_strong_semantic(http, state, questions):
        # Strong zero-lexical-overlap semantic lead for Ch 2 -> Prism's semantic understanding survives!
        return {"answers": {"best_chapter": {"probabilities": {"b1_c01": 0.12, "b1_c02": 0.88}}}, "elapsed_ms": 9}

    sv_client.prism_evaluate = fake_strong_semantic  # type: ignore[method-assign]
    sem_res = asyncio.run(sv_client.rank_chapters(None, "eliminating unnecessary commitments", cands))  # type: ignore[arg-type]
    assert sem_res["ranked"][0][0] == "b1_c02"

    # 3. Network outage falls back cleanly to offline mode
    class OutagePrism:
        async def rank_chapters(self, *_args):
            raise httpx.ReadTimeout("prism timeout")

    outage_res = _rec(store, "3 min on variable density", sarvam=OutagePrism())
    assert outage_res["mode"] == "offline"
    assert outage_res["picks"][0]["book_title"] == "Variable Density"

    # 4. Large 400-chapter shelf: offline measures at most 4 finalists, and Prism pool rescues deep Ch #399!
    with store._conn() as db:
        bid = store.get_library_state()["books"][0]["id"]
        db.execute("DELETE FROM chapters")
        for i in range(400):
            title = "Raft Consensus Quorum" if i == 399 else f"General Essay {i}"
            db.execute(
                "INSERT INTO chapters (id, book_id, idx, title, start_page, end_page, est_min, source) VALUES (?, ?, ?, ?, 3, 5, 4, 'toc')",
                (f"ch_{i}", bid, i + 1, title),
            )

    opened: list[Any] = []
    orig_open = fitz.open

    def track_open(*args, **kwargs):
        opened.append(args[0] if args else None)
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(fitz, "open", track_open)
    off_big = _rec(store, "3 min on Raft Consensus Quorum")
    assert off_big["picks"][0]["id"] == "ch_399"
    assert len(opened) <= 4


def test_phrase_inside_chapter_and_indic_budget(demo_store):
    match = _rec(demo_store, "I want to learn about direct preference optimization")["picks"][0]
    assert match["idx"] == 2 and match["matched_page"] == 6
    assert match["matched_phrase"] == "direct preference optimization"
    for request in ("पाँच मिनट में कोई कहानी पढ़नी है", "५ मिनट की कहानी"):
        res = _rec(demo_store, request)
        assert res["max_minutes"] == 5
        assert res["picks"][0]["shelf"] == "fiction_narrative"
