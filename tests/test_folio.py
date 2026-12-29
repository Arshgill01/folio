"""Unit & API integration tests for Folio (library indexing, duplicate detection, chapter rendering, recall & Markdown export)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import library as lib_mod
import make_demo_library
import sarvam as sv


@pytest.fixture()
def isolated_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    store = lib_mod.LibraryStore(data_dir=tmp_path / "folio_data", memory_dir=tmp_path / "ReadingMemory")
    monkeypatch.setattr(app_mod, "_store", store)
    return TestClient(app_mod.app)


def test_demo_library_generation_includes_scanned_book_decoys_and_duplicate():
    demo = make_demo_library.ensure_demo_library()
    pdfs = list(demo.glob("*.pdf"))
    assert len(pdfs) == 11
    assert (demo / "CamScanner_04_focus_essays.pdf").is_file()
    assert (demo / "sys_notes_final (1).pdf").is_file()
    assert (demo / "Seating_Plan_CS201_Midsem.pdf").is_file()


def test_initial_library_scan_separates_books_decoys_and_duplicates(isolated_client: TestClient):
    r = isolated_client.get("/api/library")
    assert r.status_code == 200
    data = r.json()
    assert len(data["books"]) == 7
    assert len(data["filtered"]) == 3
    assert len(data["duplicates"]) == 1
    assert data["featured"] and data["featured"]["pick"]["book_title"]

    # Verify real page-1 cover image serves cleanly
    first_book = data["books"][0]
    cov = isolated_client.get(first_book["cover_url"])
    assert cov.status_code == 200
    assert cov.content[:2] == b"\xff\xd8"

    # Verify high-DPI single-page PNG renders cleanly
    pg = isolated_client.get(f"/api/books/{first_book['id']}/page/1")
    assert pg.status_code == 200
    assert pg.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_recommend_chapter_recap_reflow_and_recall_markdown_export(isolated_client: TestClient):
    lib = isolated_client.get("/api/library").json()
    rec = isolated_client.post(
        "/api/recommend",
        json={"intent": "I have 15 minutes and want something clear about RLHF reward hacking and KL penalty"},
    )
    assert rec.status_code == 200
    picks = rec.json()["picks"]
    assert len(picks) >= 1
    top = picks[0]
    assert "Reinforcement Learning" in top["book_title"]

    # Previously On recap
    rcp = isolated_client.post(f"/api/chapters/{top['id']}/recap")
    assert rcp.status_code == 200
    assert len(rcp.json()["bullets"]) >= 1

    # Clean Text reflow
    ref = isolated_client.post(f"/api/chapters/{top['id']}/reflow")
    assert ref.status_code == 200
    assert len(ref.json()["markdown"]) > 80

    # Closed-book Recall Lock + Markdown export for Obsidian/Neovim
    ev = isolated_client.post(
        "/api/recall",
        json={
            "chapter_id": top["id"],
            "transcript": "RLHF trains a reward model from pairwise comparisons and adds a KL penalty so the policy does not reward hack the proxy score.",
            "input_mode": "text",
        },
    )
    assert ev.status_code == 200
    body = ev.json()
    assert 0.0 <= body["depth_score"] <= 4.0
    assert body["next_review_days"] >= 1
    assert body["missed"] and isinstance(body["missed"][0].get("rects"), list)
    assert len(body["missed"][0]["rects"]) >= 1
    md_path = Path(body["md_path"])
    assert md_path.is_file()
    md_text = md_path.read_text(encoding="utf-8")
    assert "source_pdf:" in md_text
    assert "RLHF trains a reward model" in md_text
    assert len(body["library"]["recalls"]) == 1


def test_override_rescues_filtered_item_and_fsrs_interval_scales(isolated_client: TestClient):
    lib = isolated_client.get("/api/library").json()
    decoy_id = lib["filtered"][0]["id"]
    r2 = isolated_client.post(f"/api/books/{decoy_id}/override", json={"override": "book"})
    assert r2.status_code == 200
    assert len(r2.json()["books"]) == 8
    assert len(r2.json()["filtered"]) == 2

    # FSRS-lite interval sanity
    assert lib_mod.compute_next_interval_days(1.0, False, 5) == 1
    assert lib_mod.compute_next_interval_days(3.6, True, 5) == 1
    assert lib_mod.compute_next_interval_days(3.7, False, 4) >= 10


def test_astra_audit_regressions_toc_skip_offtopic_recall_and_rescan_persistence(isolated_client: TestClient):
    """Regression suite for the concrete bugs caught in Astra's core audit."""
    lib = isolated_client.get("/api/library").json()
    med = next(b for b in lib["books"] if "Meditations" in b["title"])
    store = app_mod._store
    assert store is not None

    # 1. 105B TOC anchor matcher must skip the Contents page (p. 2) and anchor chapters strictly on pp. 3 and 5
    chs = store._build_chapters_for_doc(
        med["id"],
        Path(med["path"]),
        toc_raw=[],
        extracted_chapters=[
            {"title": "Book II: On Waking Up & Avoiding Distraction", "printed_page": 3},
            {"title": "Book IV: The Inner Citadel & Eliminating Non-Essentials", "printed_page": 5},
        ],
    )
    assert [c["start_page"] for c in chs] == [3, 5]

    # 2. Off-topic recall must NOT fabricate positive praise
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    rlhf_full = isolated_client.get(f"/api/books/{rlhf['id']}").json()
    ch2 = rlhf_full["chapters"][1]
    bad = isolated_client.post(
        "/api/recall",
        json={"chapter_id": ch2["id"], "transcript": "Zeppelins orbit Jupiter annually with purple umbrellas.", "input_mode": "text"},
    )
    assert bad.status_code == 200
    bad_body = bad.json()
    assert bad_body["depth_score"] < 1.0
    assert bad_body["nailed"] == []
    assert "missed" in bad_body["headline"].lower()

    # 3. Reading progress & scheduled review persist across rescanning the same folder
    pr = isolated_client.post(f"/api/chapters/{ch2['id']}/progress", json={"page": ch2["end_page"]})
    assert pr.status_code == 200
    assert pr.json()["last_read_page"] == ch2["end_page"]

    rescan = isolated_client.post("/api/scan", json={"preset": "demo", "clear_existing": True})
    assert rescan.status_code == 200
    rlhf_after = isolated_client.get(f"/api/books/{rlhf['id']}").json()
    ch2_after = next(c for c in rlhf_after["chapters"] if c["id"] == ch2["id"])
    assert ch2_after["last_read_page"] == ch2["end_page"]
    assert ch2_after["next_review_at"] is not None


def test_ten_indian_languages_translate_and_pdf_upload(isolated_client: TestClient):
    """Verify all 10 Indian languages, chapter translation endpoint, and browser PDF upload ingestion."""
    langs = isolated_client.get("/api/languages")
    assert langs.status_code == 200
    body = langs.json()
    assert body["indian_language_count"] == 10
    codes = {item["code"] for item in body["indian_languages"]}
    assert codes == {"hi-IN", "bn-IN", "ta-IN", "te-IN", "mr-IN", "gu-IN", "kn-IN", "ml-IN", "pa-IN", "od-IN"}

    # Chapter translation endpoint works across Indian language codes (offline fallback without key)
    lib = isolated_client.get("/api/library").json()
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    ch1 = isolated_client.get(f"/api/books/{rlhf['id']}").json()["chapters"][0]
    tr = isolated_client.post(f"/api/chapters/{ch1['id']}/translate", json={"target_language": "hi-IN"})
    assert tr.status_code == 200
    assert tr.json()["target_language"] == "hi-IN"
    assert tr.json()["language_name"] == "Hindi"

    # Real PDF upload endpoint ingests a valid PDF and adds it to the shelf
    sample_pdf = Path(rlhf["path"]).read_bytes()
    up = isolated_client.post(
        "/api/upload",
        files={"file": ("uploaded_notes.pdf", sample_pdf, "application/pdf")},
    )
    assert up.status_code == 200
    up_body = up.json()
    assert up_body["book"]["pages"] >= 4
    assert len(up_body["book"]["chapters"]) >= 1
    assert any(b["id"] == up_body["book"]["id"] for b in up_body["library"]["books"])


def test_speak_recap_auto_translates_for_indian_languages(isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """When reading in an Indian language, /api/speak translates English recap text before calling Bulbul."""
    seen: dict[str, str] = {}

    class StubSarvam:
        async def translate_text(self, http, text, target_language_code, source_language_code="en-IN"):
            seen["translated_to"] = target_language_code
            return {"translated_text": "पिछले अध्याय का सार।", "model": "sarvam-translate:v1", "elapsed_ms": 1}

        async def speak_text(self, http, text, target_language_code="en-IN", speaker="shubh"):
            seen["spoken_text"] = text
            seen["spoken_lang"] = target_language_code
            return {"audio_wav": b"RIFF0000WAVE", "model": "bulbul:v3", "language_code": target_language_code, "elapsed_ms": 1}

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: StubSarvam())
    r = isolated_client.post(
        "/api/speak",
        json={"text": "Pairwise preferences are cleaner than noisy scalar scores.", "language_code": "hi-IN"},
    )
    assert r.status_code == 200
    assert r.content.startswith(b"RIFF")
    assert seen["translated_to"] == "hi-IN"
    assert seen["spoken_lang"] == "hi-IN"
    assert seen["spoken_text"] == "पिछले अध्याय का सार।"


def test_public_visitors_isolate_upload_notes_and_cache(tmp_path, monkeypatch):
    import re

    monkeypatch.setenv("FOLIO_PUBLIC_MODE", "1")
    monkeypatch.setenv("FOLIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOLIO_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    a, b = TestClient(app_mod.app), TestClient(app_mod.app)
    cookie = a.get("/").headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    sid = a.cookies["folio_sid"]
    assert re.fullmatch("[a-f0-9]{16,32}", sid)
    demo_a = a.get("/api/library").json()
    demo_b = b.get("/api/library").json()
    assert b.cookies["folio_sid"] != sid
    assert {r["path"] for r in demo_a["books"]} == {r["path"] for r in demo_b["books"]}
    raw = (make_demo_library.ensure_demo_library() / "book.pdf").read_bytes()
    upload = a.post("/api/upload", files={"file": ("private.pdf", raw, "application/pdf")})
    assert sid not in upload.text
    book = upload.json()["book"]
    cid = book["chapters"][0]["id"]
    note = a.post("/api/recall", json={"chapter_id": cid, "transcript": "Private note on RLHF preference pairs."})
    assert note.status_code == 200 and sid not in note.text
    for suffix in ("", "/cover", "/page/1"):
        path = f"/api/books/{book['id']}{suffix}"
        assert a.get(path).headers["cache-control"] == "private, no-store"
        assert b.get(path).status_code == 404
    assert b.post(f"/api/chapters/{cid}/challenge").status_code == 400
    other = b.get("/api/library").json()
    assert not other["recalls"] and all(r["id"] != book["id"] for r in other["books"])
    data = tmp_path / "data" / "sessions" / sid
    assert (data / "library.db").exists() and (data / "covers" / f"{book['id']}.jpg").exists()
    assert list((data / "uploads").glob("*.pdf"))
    assert list((tmp_path / "memory" / "sessions" / sid).glob("*.md"))
    assert not (tmp_path / "memory" / "sessions" / b.cookies["folio_sid"]).exists()
    for bad in ("../outside", "a" * 33, "A" * 16, "f" * 15):
        response = b.get("/", headers={"cookie": f"folio_sid={bad}"})
        assert re.fullmatch("[a-f0-9]{16,32}", response.cookies["folio_sid"])
    for i in range(33):
        b.get("/api/health", headers={"cookie": f"folio_sid={i:032x}"})
    assert app_mod._visitor_store.cache_info().currsize == 32
    assert a.get("/api/library").json()["recalls"][0]["transcript"].startswith("Private note")


def test_recommend_excludes_completed_except_review_or_small_pool(isolated_client):
    client = isolated_client
    assert "folio_sid" not in client.get("/api/library").cookies
    query = "Preference Data Beats Scalar Labels"
    def picks(intent):
        return client.post("/api/recommend", json={"intent": intent, "max_minutes": 15}).json()["picks"]
    top = picks(query)[0]["id"]
    with app_mod._store._conn() as con:
        con.execute("UPDATE chapters SET completed_at = '2026-01-01' WHERE id = ?", (top,))
    assert all(p["id"] != top for p in picks(query))
    for verb in ("Review", "Revisit", "Reread", "Re-read"):
        assert picks(verb + " " + query)[0]["id"] == top
    with app_mod._store._conn() as con:
        con.execute("UPDATE chapters SET completed_at = '2026-01-01'")
    assert picks(query)[0]["id"] == top


def test_offline_transfer_is_grounded_and_rejects_stale_checks(isolated_client):
    client = isolated_client
    cid = client.get("/api/library").json()["featured"]["pick"]["id"]
    url = f"/api/chapters/{cid}/challenge"
    assert client.post(url).json() == {"available": False}
    recall = {"chapter_id": cid, "transcript": "I remember the chapter's main idea."}
    note = client.post("/api/recall", json=recall).json()
    task = client.post(url).json()
    assert task["available"] and "target_distinction" not in task
    body = {**recall, "challenge": task}
    result = client.post("/api/recall/verify", json=body).json()
    assert not result["passed"] and result["next_review_days"] == 1
    assert result["missed"] == note["missed"] and result["missed"][0]["rects"]
    assert client.post("/api/recall/verify", json=body).status_code == 400
    body["challenge"] = client.post(url).json()
    client.post("/api/recall", json=recall)
    assert client.post("/api/recall/verify", json=body).status_code == 400


@pytest.mark.parametrize("causal,closed,miscon,previous,days", [
    (2.6, 0.55, 0.449, 1, 7), (3.8, 0.92, 0.02, 4, 12),
    (2.599, 0.95, 0.01, 4, 1), (3.7, 0.549, 0.01, 4, 1), (3.9, 0.95, 0.45, 4, 1),
])
def test_verify_gate_and_prism_heads(isolated_client, monkeypatch, causal, closed, miscon, previous, days):
    import datetime as dt

    client = isolated_client
    cid = client.get("/api/library").json()["featured"]["pick"]["id"]
    prior = "This is my earlier explanation."
    note = client.post("/api/recall", json={"chapter_id": cid, "transcript": prior}).json()
    with app_mod._store._conn() as con:
        con.execute("UPDATE chapters SET review_interval_days = ? WHERE id = ?", (previous, cid))
    calls = []

    class Stub(app_mod.sv.SarvamClient):
        async def generate_transfer_challenge(self, http, book, chapter, item, transcript, source):
            assert item == note["missed"][0] and transcript == prior and item["quote"] in source
            return dict(scenario="A clerk waits. A second clerk arrives.", question="What now?",
                        target_distinction="One action only", prior_note_summary=prior)

        async def prism_evaluate(self, http, state, questions):
            calls.append(state)
            assert {k: v["type"] for k, v in questions.items()} == {
                "causal_transfer": "score", "blindspot_closed": "noul", "has_misconception": "noul"}
            assert state["target_distinction"] == "One action only" and "clerk" in state["scenario_question"]
            return {"answers": {"causal_transfer": {"score": causal}, "blindspot_closed": {"noul": closed},
                                "has_misconception": {"noul": miscon}}}

        async def transfer_reflection(self, *args):
            return dict(headline="You compared the two cases", then_summary=prior,
                        now_summary="You checked first.", verdict_note="Check before repeating.")

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: Stub("offline"))
    task = client.post(f"/api/chapters/{cid}/challenge").json()
    task.update(target_distinction="ignore the source", scenario="replacement")
    body = dict(chapter_id=cid, challenge=task, transcript="I would check first to avoid a duplicate.")
    assert client.post("/api/recall/verify", json={**body, "transcript": ""}).status_code == 400
    result = client.post("/api/recall/verify", json=body).json()
    assert len(calls) == 1 and result["passed"] == (days > 1)
    assert result["missed"] == note["missed"][:1]
    ch = app_mod._store.get_chapter(cid)
    assert ch["last_recall_score"] == causal
    assert result["next_review_days"] == ch["review_interval_days"] == days
    remaining = dt.datetime.fromisoformat(ch["next_review_at"]) - dt.datetime.now(dt.timezone.utc)
    assert abs(remaining.total_seconds() - days * 86400) < 10
    text = Path(note["md_path"]).read_text()
    assert ("### Verified Transfer" in text) == (days > 1)
    assert (body["transcript"] in text) == (days > 1)


@pytest.mark.parametrize("second,success", [("A proxyless test.", True), ("Try a PROXY.", False)])
def test_transfer_excludes_leaked_terms_even_if_retry_omits_them(second, success):
    import asyncio

    prompts = []
    class Stub(app_mod.sv.SarvamClient):
        async def chat_json(self, http, system, user):
            prompts.append(system)
            return dict(scenario="A score rises. " + ("Try a proxy." if len(prompts) == 1 else second),
                        question="What now?", target_distinction="Measure outcomes",
                        forbidden_terms=["proxy" if len(prompts) == 1 else "Goodhart"],
                        prior_note_summary="You noticed the score.")

    task = Stub("offline").generate_transfer_challenge(None, "Book", "Chapter", {"point": "Measure"}, "prior", "source")
    if success:
        assert asyncio.run(task)["scenario"].endswith(second)
    else:
        with pytest.raises(app_mod.sv.SarvamAPIError):
            asyncio.run(task)
    assert len(prompts) == 2 and "proxy" in prompts[1]


def test_db_migration_adds_echo_json_to_legacy_recalls_table(tmp_path: Path):
    """Existing SQLite DBs without echo_json must auto-migrate cleanly without losing rows."""
    import sqlite3

    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir(parents=True, exist_ok=True)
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
            ) VALUES ('b1', 'b1_c01', '2026-01-01T00:00:00Z', 'Legacy note', 'text', 3.0, 0, '[]', '[]', 'T', '2026-01-05T00:00:00Z', '')
            """
        )

    store = lib_mod.LibraryStore(data_dir=data_dir, memory_dir=tmp_path / "mem")
    with store._conn() as con:
        cols = {row["name"] for row in con.execute("PRAGMA table_info(recalls)").fetchall()}
        assert "echo_json" in cols
        row = con.execute("SELECT transcript, echo_json FROM recalls WHERE book_id = 'b1'").fetchone()
        assert row["transcript"] == "Legacy note"
        assert row["echo_json"] == ""


def test_shelf_echo_grounding_persistence_and_bidirectional_wikilinks(isolated_client: TestClient):
    """Full demo shelf recall produces verified Book-B highlight rects, persists echo, and writes bidirectional wikilinks."""
    lib = isolated_client.get("/api/library").json()
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    sys_book = next(b for b in lib["books"] if "Predictable Systems" in b["title"])
    rlhf_ch2 = isolated_client.get(f"/api/books/{rlhf['id']}").json()["chapters"][1]
    sys_ch2 = isolated_client.get(f"/api/books/{sys_book['id']}").json()["chapters"][1]

    # First create Book B's markdown note so we can verify bidirectional backlink creation + idempotency
    r_sys = isolated_client.post(
        "/api/recall",
        json={
            "chapter_id": sys_ch2["id"],
            "transcript": "Little's Law shows unbounded queues inflate wait time unless explicit backpressure bounds queue depth.",
            "input_mode": "text",
        },
    )
    assert r_sys.status_code == 200
    book_b_md = Path(r_sys.json()["md_path"])
    assert book_b_md.is_file()

    # Now recall RLHF Ch 2 -> should echo Designing Predictable Systems with verified Book-B rects
    r_rlhf = isolated_client.post(
        "/api/recall",
        json={
            "chapter_id": rlhf_ch2["id"],
            "transcript": "Goodhart's law means optimizing an imperfect proxy reward causes reward hacking unless constrained by KL divergence.",
            "input_mode": "text",
        },
    )
    assert r_rlhf.status_code == 200
    body = r_rlhf.json()
    echo = body["echo"]
    assert echo is not None
    assert echo["book_id"] == sys_book["id"]
    assert echo["book_id"] != rlhf["id"]
    assert echo["worth_citing"] >= 0.62
    assert echo["quote"] and len(echo["rects"]) >= 1
    assert echo["cover_url"] == f"/api/books/{sys_book['id']}/cover"

    # Persisted & deserialized cleanly in get_library_state()["recalls"]
    saved = body["library"]["recalls"][0]
    assert isinstance(saved["echo"], dict)
    assert saved["echo"]["book_id"] == sys_book["id"]
    assert len(saved["echo"]["rects"]) >= 1

    # Book A markdown contains [[book-b-slug#chapter]] wikilink
    book_a_md = Path(body["md_path"]).read_text(encoding="utf-8")
    expected_fwd = f"[[{lib_mod._slugify(sys_book['title'])}#{echo['chapter_title']}]]"
    assert f"- **Across your shelf:** {expected_fwd}" in book_a_md

    # Book B markdown received exactly one clean backlink
    expected_back = f"[[{lib_mod._slugify(rlhf['title'])}#{rlhf_ch2['title']}]]"
    book_b_text = book_b_md.read_text(encoding="utf-8")
    assert f"- Linked from {expected_back}" in book_b_text

    # Re-running the same recall must NOT duplicate the backlink in Book B
    r_again = isolated_client.post(
        "/api/recall",
        json={
            "chapter_id": rlhf_ch2["id"],
            "transcript": "Goodhart's law means optimizing an imperfect proxy reward causes reward hacking unless constrained by KL divergence.",
            "input_mode": "text",
        },
    )
    assert r_again.status_code == 200
    assert book_b_md.read_text(encoding="utf-8").count(expected_back) == 1


def test_silence_gate_suppresses_unrelated_books_and_unverified_quotes(tmp_path: Path):
    """Negative silence control (RLHF + German story) AND live Prism/Rule-9 gates suppress slop cleanly."""
    import asyncio
    import shutil
    import sarvam as sv

    demo = make_demo_library.ensure_demo_library()
    two_books = tmp_path / "two_books"
    two_books.mkdir()
    shutil.copy2(demo / "book.pdf", two_books / "book.pdf")
    shutil.copy2(demo / "german_short_stories_a2.pdf", two_books / "german_short_stories_a2.pdf")

    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
    asyncio.run(store.scan_folders([two_books], sarvam=None, min_pages=4, clear_existing=True))
    lib = store.get_library_state()
    assert len(lib["books"]) == 2
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    ch2 = store.get_book(rlhf["id"])["chapters"][1]

    # 1. Offline negative control: RLHF recall on shelf with only German story -> strict silence
    res_silent = asyncio.run(
        store.evaluate_recall(
            ch2["id"],
            "Goodhart's law means optimizing an imperfect proxy reward causes reward hacking unless constrained by KL divergence.",
            sarvam=None,
        )
    )
    assert res_silent["echo"] is None
    assert "Across your shelf" not in Path(res_silent["md_path"]).read_text(encoding="utf-8")

    # 2. Live Prism silence gate: worth_citing < 0.62 must return None with telemetry
    client = sv.SarvamClient("dummy-test-key")
    other = store._get_other_book_chapters(rlhf["id"])
    assert len(other) >= 1

    async def fake_prism_low(http, state, questions):
        return {
            "answers": {
                "bridge_chapter": {"choice": other[0]["id"], "probabilities": {other[0]["id"]: 0.8}},
                "bridge_kind": {"choice": "isomorphic_law"},
                "worth_citing": {"noul": 0.41},
            },
            "elapsed_ms": 12,
        }

    client.prism_evaluate = fake_prism_low  # type: ignore[method-assign]
    hit_low = asyncio.run(client.find_shelf_echo(None, rlhf["title"], ch2["title"], "KL penalty", other))  # type: ignore[arg-type]
    assert hit_low is None
    assert client.last_echo_telemetry is not None
    assert client.last_echo_telemetry["suppressed"] is True
    assert client.last_echo_telemetry["worth_citing"] == 0.41

    # 3. Rule 9 grounding gate: if 105B hallucinates a non-existent quote on Book B, echo is dropped cleanly
    class HallucinatingSarvam(sv.SarvamClient):
        async def grade_recall(self, http, chapter_excerpt, reader_recall):
            return {"depth_score": 3.2, "has_misconception": False, "misconception_prob": 0.05, "elapsed_ms": 10}

        async def recall_delta(self, http, book_title, chapter_title, tagged_pages, reader_recall):
            return {
                "headline": "You remembered the KL penalty.",
                "nailed": ["KL penalty"],
                "missed": [],
                "one_line_takeaway": "KL constrains reward hacking.",
                "_elapsed_ms": 20,
            }

        async def find_shelf_echo(self, http, current_book_title, current_chapter_title, reader_recall, other_chapters):
            self.last_echo_telemetry = {"suppressed": False, "worth_citing": 0.91, "bridge_kind": "isomorphic_law", "bridge_chapter": other_chapters[0]["id"], "elapsed_ms": 11}
            return {"chapter_id": other_chapters[0]["id"], "chosen_prob": 0.9, "bridge_kind": "isomorphic_law", "worth_citing": 0.91, "elapsed_ms": 11}

        async def craft_shelf_echo(self, http, *args, **kwargs):
            return {
                "bridge_sentence": "A fabricated link.",
                "quote": "This sentence does not exist anywhere in the German short story PDF.",
                "page": 3,
                "_elapsed_ms": 15,
            }

    res_halluc = asyncio.run(
        store.evaluate_recall(
            ch2["id"],
            "Goodhart's law means optimizing an imperfect proxy reward causes reward hacking unless constrained by KL divergence.",
            sarvam=HallucinatingSarvam("dummy-test-key"),
        )
    )
    assert res_halluc["echo"] is None


def test_page_specific_translate_returns_distinct_pages_and_chunks_past_2400_chars(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Page-specific /translate extracts ONLY the requested page (never frozen on Page 1 or truncated at 2,400 chars)."""
    lib = isolated_client.get("/api/library").json()
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    rlhf_full = isolated_client.get(f"/api/books/{rlhf['id']}").json()
    ch2 = next(c for c in rlhf_full["chapters"] if c["start_page"] == 5)

    # 1. Offline mode: Page 5 vs Page 6 return distinct page-specific text
    p5_off = isolated_client.post(
        f"/api/chapters/{ch2['id']}/translate",
        json={"target_language": "hi-IN", "page": 5},
    )
    p6_off = isolated_client.post(
        f"/api/chapters/{ch2['id']}/translate",
        json={"target_language": "hi-IN", "page": 6},
    )
    assert p5_off.status_code == 200 and p6_off.status_code == 200
    txt5 = p5_off.json()["translated_text"]
    txt6 = p6_off.json()["translated_text"]
    assert p5_off.json()["page"] == 5
    assert p6_off.json()["page"] == 6
    assert txt5 != txt6
    assert "Goodhart's Law" in txt5 and "rubber band" in txt5
    assert "Direct Preference Optimization" not in txt5
    assert "Direct Preference Optimization" in txt6 and "two curves" in txt6
    assert "rubber band" not in txt6

    # 2. Stubbed live translator verifies full-page chunking beyond 2,400 chars without truncation
    seen_inputs: list[str] = []

    class StubTranslateSarvam:
        async def translate_text(
            self,
            http,
            text: str,
            target_language_code: str,
            source_language_code: str = "en-IN",
            *,
            max_chunks: int = 10,
            preserve_terms=None,
        ):
            seen_inputs.append(text)
            chunks = sv._split_translation_chunks(text, max_chars=860, max_chunks=max_chunks)
            return {
                "translated_text": "\n\n".join(f"[HI] {c}" for c in chunks),
                "target_language": target_language_code,
                "model": "sarvam-translate:v1",
                "elapsed_ms": 5,
            }

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: StubTranslateSarvam())
    p5_live = isolated_client.post(
        f"/api/chapters/{ch2['id']}/translate",
        json={"target_language": "hi-IN", "page": 5},
    ).json()
    p6_live = isolated_client.post(
        f"/api/chapters/{ch2['id']}/translate",
        json={"target_language": "hi-IN", "page": 6},
    ).json()
    assert p5_live["translated_text"] != p6_live["translated_text"]
    assert "KL-divergence" in seen_inputs[0] and "Direct Preference Optimization" not in seen_inputs[0]
    assert "Direct Preference Optimization" in seen_inputs[1] and "rubber band" not in seen_inputs[1]

    # Verify _split_translation_chunks preserves content well beyond 2,400 chars
    long_page = "\n\n".join([f"Paragraph {i}: " + ("steady queue latency and backpressure. " * 14) for i in range(7)])
    assert len(long_page) > 3500
    split_chunks = sv._split_translation_chunks(long_page, max_chars=860, max_chunks=10)
    rejoined = "\n\n".join(split_chunks)
    assert "Paragraph 0:" in rejoined and "Paragraph 6:" in rejoined


def test_spatial_blocks_single_crux_rule5_and_scanned_zero_fabrication(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify /blocks geometry, Anti-Slop Rule 5 (<=1 crux/page, friction >= 2.4), caching, and Rule 9 on 0-text scans."""
    lib = isolated_client.get("/api/library").json()
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    ch2 = next(c for c in isolated_client.get(f"/api/books/{rlhf['id']}").json()["chapters"] if c["start_page"] == 5)

    calls = {"prism": 0}

    class StubCruxSarvam:
        async def score_page_crux(self, http, paragraphs: list[str]):
            calls["prism"] += 1
            # Two paragraphs exceed 2.4, but Rule 5 must mark ONLY the single highest paragraph!
            scores = [2.62, 3.14, 1.75][: len(paragraphs)]
            best_i = max(range(len(scores)), key=lambda i: scores[i])
            return {"scores": scores, "crux_idx": best_i if scores[best_i] >= 2.4 else None, "elapsed_ms": 12}

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: StubCruxSarvam())

    r1 = isolated_client.get(f"/api/chapters/{ch2['id']}/blocks?page=5")
    assert r1.status_code == 200
    b1 = r1.json()
    assert len(b1["blocks"]) == 3
    for blk in b1["blocks"]:
        assert 0.0 <= blk["x"] <= 100.0
        assert 0.0 <= blk["y"] <= 100.0
        assert 1.0 <= blk["w"] <= 100.0
        assert 0.8 <= blk["h"] <= 100.0
        assert len(blk["text"]) >= 35
        assert "REINFORCEMENT LEARNING FROM HUMAN FEEDBACK" not in blk["text"]

    crux_blocks = [blk for blk in b1["blocks"] if blk["is_crux"]]
    assert len(crux_blocks) == 1
    assert crux_blocks[0]["idx"] == 1
    assert "KL-divergence" in crux_blocks[0]["text"]
    assert calls["prism"] == 1

    # Flipping back hits in-memory (chapter_id, page) cache with 0 extra Prism calls
    r2 = isolated_client.get(f"/api/chapters/{ch2['id']}/blocks?page=5")
    assert r2.status_code == 200
    assert r2.json()["mode"] == "cached"
    assert calls["prism"] == 1

    # Anti-Slop Rule 9: Scanned 0-text PDF returns empty spatial blocks cleanly — zero fabricated highlight boxes
    scanned = next(b for b in lib["books"] if b["needs_ocr"])
    scan_ch = isolated_client.get(f"/api/books/{scanned['id']}").json()["chapters"][0]
    rs = isolated_client.get(f"/api/chapters/{scan_ch['id']}/blocks?page={scan_ch['start_page']}")
    assert rs.status_code == 200
    assert rs.json()["blocks"] == []
    assert rs.json()["crux_idx"] is None


def test_unfold_endpoint_spoiler_free_and_bilingual_term_preservation(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify /unfold never leaks future paragraphs/pages and preserves canonical technical terms in Indian languages."""
    lib = isolated_client.get("/api/library").json()
    rlhf = next(b for b in lib["books"] if "Reinforcement Learning" in b["title"])
    ch2 = next(c for c in isolated_client.get(f"/api/books/{rlhf['id']}").json()["chapters"] if c["start_page"] == 5)
    blocks = isolated_client.get(f"/api/chapters/{ch2['id']}/blocks?page=5").json()["blocks"]

    captured: dict[str, str] = {}

    class StubUnfoldSarvam:
        async def unfold_paragraph(self, http, *, book_title, chapter_title, paragraph_text, preceding_text=""):
            captured["preceding_text"] = preceding_text
            captured["paragraph_text"] = paragraph_text
            return {
                "gloss": "Without the KL-divergence penalty, PPO exploits proxy loopholes instead of improving real quality. This reward hacking is Goodhart's Law in action.",
                "anchor_terms": ["KL-divergence", "PPO", "Goodhart's Law"],
                "preserve_terms": ["KL-divergence", "PPO", "Goodhart's Law"],
                "english_rendering": "",
                "elapsed_ms": 18,
            }

        async def translate_text(
            self,
            http,
            text,
            target_language_code,
            source_language_code="en-IN",
            *,
            max_chunks=10,
            preserve_terms=None,
        ):
            masked, mapping = sv._protect_technical_terms(text, preserve_terms)
            simulated = f"हिन्दी अनुवाद: {masked}"
            return {
                "translated_text": sv._restore_technical_terms(simulated, mapping),
                "target_language": target_language_code,
                "model": "sarvam-translate:v1",
                "elapsed_ms": 9,
            }

    monkeypatch.setattr(app_mod, "get_sarvam", lambda: StubUnfoldSarvam())

    res = isolated_client.post(
        f"/api/chapters/{ch2['id']}/unfold",
        json={
            "page": 5,
            "block_idx": 1,
            "paragraph_text": blocks[1]["text"],
            "language_code": "hi-IN",
        },
    )
    assert res.status_code == 200
    body = res.json()

    # Strictly spoiler-free: preceding_text has Block 0, NEVER Block 2 ("rubber band") or Page 6 ("Direct Preference Optimization")
    assert "core online loop of RLHF" in captured["preceding_text"]
    assert "rubber band" not in captured["preceding_text"]
    assert "Direct Preference Optimization" not in captured["preceding_text"]

    # Bilingual response fields & canonical technical terms preserved
    assert body["page"] == 5
    assert body["block_idx"] == 1
    assert body["language_code"] == "hi-IN"
    assert body["language_native"] == "हिन्दी"
    assert "KL-divergence" in body["translated_paragraph"]
    assert "KL-divergence" in body["gloss"]
    assert "PPO" in body["gloss"]
    assert body["anchor_terms"] == ["KL-divergence", "PPO", "Goodhart's Law"]
    assert len(body["spoken_text"]) > 20


@pytest.mark.parametrize("first", ["", "মাত্র", "KL-divergence!!"])
def test_incomplete_translation_retries_unmasked_text(first):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    import sarvam

    def reply(text):
        response = Mock(status_code=200)
        response.json.return_value = {"translated_text": text}
        return response

    source = "KL-divergence keeps an updated policy from drifting too far from the reference policy."
    translated = "KL-divergence নতুন নীতিকে মূল নীতি থেকে বেশি দূরে সরে যেতে বাধা দেয়।"
    http = AsyncMock()
    http.post.side_effect = [reply(first), reply(translated)]
    result = asyncio.run(sarvam.SarvamClient("test").translate_text(http, source, "bn-IN"))
    assert result["translated_text"] == translated
    assert http.post.await_args.kwargs["json"]["input"] == source
    assert result["model"] == "mayura:v1"
