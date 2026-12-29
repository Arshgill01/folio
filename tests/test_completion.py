"""Explicit chapter completion, independent of recall and reading position."""
import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

import app
import library


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.setattr(app, "_store", library.LibraryStore(tmp_path / "data", tmp_path / "memory"))
    return TestClient(app.app)


def detail(client, book):
    return client.get(f"/api/books/{book['id']}").json()


def find_book(state, title="Reinforcement Learning"):
    return next(b for b in state["books"] if title in b["title"])


def finish(client, ch):
    response = client.post(f"/api/chapters/{ch['id']}/finish")
    response.raise_for_status()
    return response.json()


def read(client, ch, page):
    client.post(f"/api/chapters/{ch['id']}/progress", json={"page": page}).raise_for_status()


def test_finish_idempotent_even_after_rereading(client):
    assert client.post("/api/chapters/nonexistent/finish").status_code == 404
    book = find_book(client.get("/api/library").json())
    first, second, _ = detail(client, book)["chapters"]
    state = finish(client, first)
    assert finish(client, first) == state
    assert find_book(state)["next_chapter_id"] == second["id"]
    assert find_book(state)["remaining_minutes"] < book["remaining_minutes"]
    completed = detail(client, book)["chapters"][0]["completed_at"]
    assert completed
    read(client, first, first["start_page"])
    assert find_book(finish(client, first))["completed_chapters"] == 1
    after = detail(client, book)["chapters"][0]
    assert after["completed_at"] == completed
    assert after["last_read_page"] == first["end_page"]


def test_recall_and_completion_are_independent(client):
    book = find_book(client.get("/api/library").json())
    first = detail(client, book)["chapters"][0]
    payload = {"chapter_id": first["id"], "transcript": "Pairwise comparisons avoid unreliable scalar ratings."}
    before = find_book(client.post("/api/recall", json=payload).json()["library"])
    assert before["completed_chapters"] == 0
    assert before["remaining_minutes"] == book["remaining_minutes"]
    assert before["next_chapter_id"] == first["id"]
    due = detail(client, book)["chapters"][0]["next_review_at"]
    assert due
    finish(client, first)
    after = detail(client, book)["chapters"][0]
    assert after["completed_at"] and after["next_review_at"] == due
    client.post("/api/recall", json=payload).raise_for_status()
    assert detail(client, book)["chapters"][0]["completed_at"] == after["completed_at"]


def test_remaining_minutes_on_shelf_and_book(client, tmp_path):
    with fitz.open() as doc:
        for i in range(12):
            page = doc.new_page()
            assert page.insert_textbox((60, 70, 530, 780), "A long sentence about the tide. " * 36) > 0
        doc.set_toc([[1, "The tide", 1], [1, "The crossing", 7]])
        doc.save(tmp_path / "Voyages.pdf")
    state = client.post("/api/scan", json={"preset": "custom", "folders": [str(tmp_path)]}).json()
    book = state["books"][0]
    first, second = detail(client, book)["chapters"]
    initial = first["est_min"] + second["est_min"]
    assert book["remaining_minutes"] == initial
    for page, expected in [(1, initial), (4, initial * .75), (6, second["est_min"] + 1)]:
        read(client, first, page)
        shelf = client.get("/api/library").json()["books"][0]
        assert shelf["remaining_minutes"] == detail(client, book)["remaining_minutes"] == expected
    assert finish(client, first)["books"][0]["remaining_minutes"] == second["est_min"]
    done = finish(client, second)["books"][0]
    assert done["remaining_minutes"] == 0 and done["next_chapter_id"] is None


def test_skip_then_resume_out_of_order(client):
    book = find_book(client.get("/api/library").json())
    first, second, third = detail(client, book)["chapters"]
    assert find_book(finish(client, second))["next_chapter_id"] == first["id"]
    read(client, third, third["end_page"])
    resume = client.get("/api/library").json()["featured"]
    assert resume["mode"] == "continue" and resume["pick"]["id"] == third["id"]
    assert resume["pick"]["last_read_page"] == third["end_page"]
    assert find_book(finish(client, third))["next_chapter_id"] == first["id"]


def test_return_to_previous_book(client):
    state = client.get("/api/library").json()
    previous = detail(client, find_book(state))["chapters"][1]
    read(client, previous, previous["end_page"])
    for chapter in detail(client, find_book(state, "Meditations"))["chapters"]:
        state = finish(client, chapter)
    assert state["featured"]["mode"] == "continue"
    assert state["featured"]["pick"]["id"] == previous["id"]
    assert state["featured"]["pick"]["last_read_page"] == previous["end_page"]


def test_finished_books_only_featured_for_due_checks(client):
    state = client.get("/api/library").json()
    first = state["featured"]["pick"]
    for book in state["books"]:
        for ch in detail(client, book)["chapters"]:
            state = finish(client, ch)
        if state["featured"]:
            assert state["featured"]["pick"]["book_id"] != book["id"]
    assert state["featured"] is None
    for book in state["books"]:
        assert book["completed_chapters"] == book["chapter_count"]
        assert book["remaining_minutes"] == 0 and book["next_chapter_id"] is None
    with app._store._conn() as db:
        db.execute("UPDATE chapters SET next_review_at = '2000-01-01' WHERE id = ?", (first["id"],))
    due = client.get("/api/library").json()["featured"]
    assert due["mode"] == "due" and due["pick"]["id"] == first["id"]


def test_completion_and_progress_survive_rescan(client):
    book = find_book(client.get("/api/library").json())
    first, second, _ = detail(client, book)["chapters"]
    finish(client, first)
    read(client, second, second["end_page"])
    before = detail(client, book)
    state = client.post("/api/scan", json={"preset": "demo", "clear_existing": True}).json()
    after = detail(client, book)
    for key in ("completed_chapters", "chapter_count", "remaining_minutes", "next_chapter_id"):
        assert find_book(state)[key] == after[key] == before[key]
    assert after["chapters"][0]["completed_at"] == before["chapters"][0]["completed_at"]
    assert state["featured"]["pick"]["last_read_page"] == second["end_page"]
    assert state["featured"]["pick"]["id"] == second["id"]


def test_bookmark_and_progress_survive_switching_folders(client, tmp_path):
    import shutil
    import make_demo_library

    first = client.get("/api/library").json()["featured"]["pick"]
    cid, page = first["id"], first["start_page"]
    read(client, first, page + 1)
    mark = f"/api/chapters/{cid}/bookmark"
    assert client.post(mark, json={"page": page, "block_idx": 999}).status_code == 400
    state = client.post(mark, json={"page": page, "block_idx": 0}).json()
    passage = find_book(state, "Ferry")["bookmark"]["passage"]
    assert "Leela" in passage
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy(make_demo_library.ensure_demo_library() / "book.pdf", other)
    state = client.post("/api/scan", json={"preset":"custom","folders":[str(other)]}).json()
    assert len(state["books"]) == 1
    assert client.get("/api/books/" + first["book_id"]).status_code == 404
    rec = client.post("/api/recommend", json={"intent":"a story"}).json()
    assert all(p["book_id"] != first["book_id"] for p in rec["picks"])
    restored = client.post("/api/scan", json={"preset":"demo"}).json()
    assert find_book(restored, "Ferry")["bookmark"]["passage"] == passage
    assert restored["featured"]["pick"]["last_read_page"] == page + 1


def test_uploaded_decoy_stays_off_shelf_and_duplicate_preserves_history(client):
    import make_demo_library

    root = make_demo_library.ensure_demo_library()
    raw = (root / "Seating_Plan_CS201_Midsem.pdf").read_bytes()
    result = client.post("/api/upload", files={"file":("classroom.pdf",raw)}).json()
    assert not result["library"]["books"] and len(result["library"]["filtered"]) == 1
    pdf = (root / "ferry.pdf").read_bytes()
    result = client.post("/api/upload", files={"file":("story.pdf",pdf)}).json()
    first = result["book"]["chapters"][0]
    finish(client, first)
    repeat = client.post("/api/upload", files={"file":("renamed.pdf",pdf)}).json()
    assert repeat["mode"] == "duplicate" and repeat["book"]["completed_chapters"] == 1
    assert len(repeat["library"]["books"]) == 1


def test_resume_recap_never_sends_the_unread_page(client, monkeypatch):
    class Recap:
        async def previously_on(self, http, book, title, prior, notes):
            assert "Long Page One" in prior and "Unread" not in prior
            assert not notes
            return {"beats":[{"body":"Leela sold a single ticket to a young boy."}]}

    story = app.get_store().data_dir / "resume.pdf"
    with fitz.open() as doc:
        for text in ("Long Page One begins with a quiet house beside the sea.", "Unread: the house was empty."):
            doc.new_page().insert_textbox((72, 72, 500, 700), text)
        doc.save(story)
    ch = client.get("/api/library").json()["featured"]["pick"]
    with app.get_store()._conn() as con:
        con.execute("UPDATE books SET path = ? WHERE id = ?", (str(story), ch["book_id"]))
        con.execute("UPDATE chapters SET start_page = 1, end_page = 2 WHERE id = ?", (ch["id"],))
    monkeypatch.setattr(app, "get_sarvam", lambda: Recap())
    recap = client.post(f"/api/chapters/{ch['id']}/recap?page=2").json()
    assert recap["mode"] == "live"


def test_sample_story_asks_and_recaps_only_from_pages_read(client):
    book = detail(client, find_book(client.get("/api/library").json(), "Last Ferry"))
    first, second = book["chapters"][:2]
    asked = client.post(f"/api/chapters/{first['id']}/tomorrow/suggest", json={"start_page": 3, "end_page": 4}).json()
    assert asked["mode"] == "written" and asked["source_page"] == 4
    assert asked["question"] == "What did Leela put in her shopping bag?" and "bell" in asked["quote"]
    recap = client.post(f"/api/chapters/{second['id']}/recap?page=5").json()
    said = " ".join(recap["bullets"])
    assert "Leela" in said and "steel box" in said
    assert not any(ahead in said for ahead in ("phone", "mother", "hospital", "mango"))


def test_recall_answers_what_was_forgotten_and_notes_show_kept_lines(client):
    book = detail(client, find_book(client.get("/api/library").json(), "Last Ferry"))
    ch = book["chapters"][0]
    res = client.post("/api/recall", json={"chapter_id": ch["id"], "transcript": "The boy wanted to go slowly. I forgot what Leela put in her bag."}).json()
    assert res["headline"] == "One part slipped away."
    assert res["missed"][0]["asked"] and res["missed"][0]["quote"].startswith("She put the bell")
    client.post(f"/api/chapters/{ch['id']}/bookmark", json={"page": 4, "block_idx": 2})
    client.put(f"/api/books/{book['id']}/tomorrow", json={"chapter_id": ch["id"], "question": "What is in the bag?"})
    client.patch(f"/api/books/{book['id']}/tomorrow/answer", json={"answer": "I don’t remember"})
    notes = client.get("/api/notes").json()
    assert "slowly" in notes["kept"][0]["quote"] and notes["questions"][0]["answer"] == "I don’t remember"


def test_peek_does_not_skip_the_next_chapter(client):
    book = find_book(client.get("/api/library").json(), "Last Ferry")
    first, second, _, last = detail(client, book)["chapters"]
    read(client, last, last["start_page"])
    read(client, first, first["start_page"])
    state = finish(client, first)
    assert state["featured"]["pick"]["id"] == second["id"]
    assert state["live_api_configured"] is False and state["public_mode"] is False


def test_long_nested_contents_reach_last_page(tmp_path):
    pdf = tmp_path / "novel.pdf"
    toc = [[1, "Book Cover", 1], [1, "The novel", 2]]
    with fitz.open() as doc:
        for i in range(64):
            doc.new_page()
            if i:
                toc.append([2, f"Chapter {i}", i + 1])
        doc.set_toc(toc)
        doc.save(pdf)
    store = library.LibraryStore(tmp_path / "data", tmp_path / "notes")
    chs = store._build_chapters_for_doc("id", pdf, toc)
    assert len(chs) == 63 and chs[0]["title"] == "Chapter 1"
    assert chs[-1]["end_page"] == 64 and chs[-1]["title"] == "Chapter 63"


def test_plan_counts_only_remaining_sittings(client):
    first = client.get("/api/library").json()["featured"]["pick"]
    plan = client.get(f"/api/chapters/{first['id']}/session?minutes=5").json()
    assert plan["remaining"]["sittings"] == 4
    second = finish(client, first)["featured"]["pick"]
    remaining = client.get(f"/api/chapters/{second['id']}/session?minutes=5").json()
    assert remaining["remaining"]["sittings"] == 3


def test_rescan_extends_legacy_chapter_cap_without_erasing_history(tmp_path):
    import asyncio
    folder = tmp_path / "books"
    folder.mkdir()
    with fitz.open() as doc:
        for i in range(46):
            page = doc.new_page()
            page.insert_text((50, 90), f"Chapter {i + 1} " + "A tale in many chapters. " * 3)
        doc.set_toc([[1, f"Chapter {i + 1}", i + 1] for i in range(46)])
        doc.save(folder / "A Long Story.pdf")
    store = library.LibraryStore(tmp_path / "data", tmp_path / "notes")
    asyncio.run(store.scan_folders([folder]))
    with store._conn() as con:
        con.execute("DELETE FROM chapters WHERE idx > 40")
        first = con.execute("SELECT id FROM chapters WHERE idx = 1").fetchone()[0]
    store.finish_chapter(first)
    asyncio.run(store.scan_folders([folder]))
    with store._conn() as con:
        assert con.execute("SELECT MAX(end_page) FROM chapters").fetchone()[0] == 46
    assert store.get_chapter(first)["completed_at"]
