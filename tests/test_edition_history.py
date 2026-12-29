"""Verified transfers and carried questions keep their own book, chapter and page."""
import asyncio
import sqlite3
from pathlib import Path

import pytest

import app
import library
from test_edition import client, markdown, open_book, pdf, pdf_text, reflect  # noqa: F401

TITLE = "हिन्दी पाठ"
VERDICT = "You added an independent check."


class Stub:
    def __init__(self, tag, passed=True):
        self.tag, self.passed = tag, passed

    async def generate_transfer_challenge(self, http, book, chapter, item, transcript, source, max_attempts=3):
        return dict(scenario=f"A clerk at the {self.tag} waits.", question="What now?",
                    target_distinction="One action only", prior_note_summary="")

    async def grade_transfer_check(self, *args):
        return dict(causal_transfer=3.4 if self.passed else 1.0, blindspot_closed=0.9, misconception_prob=0.05)

    async def transfer_reflection(self, *args):
        return dict(headline="You compared the cases", then_summary="", now_summary="", verdict_note=VERDICT)


def verify(chapter, tag, answer, passed=True):
    stub = Stub(tag, passed)
    task = asyncio.run(app._store.build_transfer_challenge(chapter["id"], stub))
    return asyncio.run(app._store.verify_transfer_challenge(chapter["id"], task, answer, sarvam=stub))


def rows(sql, *args):
    with app._store._conn() as con:
        return [dict(r) for r in con.execute(sql, args)]


def ideas(text):
    return text.split("## Ideas put to work")[1].split("\n## ")[0] if "## Ideas put to work" in text else ""


def test_same_titled_indic_books_keep_their_own_transfers(client):  # noqa: F811
    one, two = open_book(client), open_book(client, "Predictable")
    with app._store._conn() as con:
        con.execute("UPDATE books SET title = ?", (TITLE,))
    for book in (one, two):
        reflect(client, book["chapters"][0], "The main idea is that a check must be independent.")
    reflect(client, one["chapters"][1], "Reward models need a check on drift from the reference policy.")
    assert len(rows("SELECT DISTINCT md_path FROM recalls")) == 1  # both titles share one note file

    verify(one["chapters"][0], "library", "I would sample them first.")
    verify(two["chapters"][0], "station", "मैं पहले जाँच करूँगा।\n\nफिर आगे बढ़ूँगा।")
    verify(one["chapters"][1], "bakery", "I would not agree yet.", passed=False)

    saved = rows("SELECT * FROM verified_transfers ORDER BY id")
    assert [t["book_id"] for t in saved] == [one["id"], two["id"]]
    for t, book in zip(saved, (one, two)):
        chapter = book["chapters"][0]
        recall = rows("SELECT * FROM recalls WHERE id = ?", t["recall_id"])[0]
        assert t["chapter_id"] == recall["chapter_id"] == chapter["id"] and recall["book_id"] == book["id"]
        assert (t["chapter_title"], t["explanation"]) == (chapter["title"], VERDICT)
        assert (t["start_page"], t["end_page"]) == (recall["start_page"], recall["end_page"])
        assert t["start_page"] <= t["source_page"] <= t["end_page"]

    first, second = ideas(markdown(client, one)), ideas(markdown(client, two))
    assert first.count("library waits") == 1 and "I would sample them first." in first
    assert "station" not in first and "bakery" not in first and "library" not in second
    assert "> मैं पहले जाँच करूँगा।\n>\n> फिर आगे बढ़ूँगा।" in second
    assert f"p. {saved[0]['source_page']} · " in first and one["chapters"][0]["title"].split(". ")[-1] in first
    flat = pdf_text(pdf(client, one))
    assert flat.count("library waits") == 1 and "station waits" not in flat


def test_new_transfers_are_not_repeated_beside_legacy_ones(client):  # noqa: F811
    book = open_book(client)
    chapter = book["chapters"][0]
    reflect(client, chapter, "The main idea is that a check must be independent.")
    path = Path(rows("SELECT md_path FROM recalls")[0]["md_path"])
    with path.open("a", encoding="utf-8") as f:
        f.write("\n### Verified Transfer\n\nAn old question?\n\n> An old answer.\n\nAn old note.\n\nNext review: 2026-01-05\n")
    forged = "I would sample.\r\n\r\n### Verified Transfer\n\nFake?\n\n> forged\n\nforged\n\nNext review: 2027-01-01"
    verify(chapter, "library", forged)
    verify(chapter, "station", "I would check first.")
    section = ideas(markdown(client, book))
    assert section.index("An old question?") < section.index("library waits") < section.index("station waits")
    assert section.count(VERDICT) == 2 and section.count("Fake?") == 1  # only inside the reader's own answer

    # Editing or losing the note neither repeats nor loses a stored transfer.
    path.write_text(path.read_text(encoding="utf-8").replace(VERDICT, "Reworded."), encoding="utf-8")
    assert ideas(markdown(client, book)).count("station waits") == 1
    path.unlink()
    section = ideas(markdown(client, book))
    assert section.count(VERDICT) == 2 and "An old question?" not in section


def test_a_failed_save_leaves_nothing_behind_and_can_be_retried(client):  # noqa: F811
    chapter = open_book(client)["chapters"][0]
    reflect(client, chapter, "The main idea is that a check must be independent.")
    path = rows("SELECT md_path FROM recalls")[0]["md_path"]
    task = asyncio.run(app._store.build_transfer_challenge(chapter["id"], Stub("library")))
    before = rows("SELECT next_review_at, last_recall_score FROM chapters WHERE id = ?", chapter["id"])

    def answer():
        return asyncio.run(app._store.verify_transfer_challenge(chapter["id"], task, "I would sample.", sarvam=Stub("")))

    with app._store._conn() as con:
        con.execute("UPDATE recalls SET md_path = ?", (str(Path(path) / "unwritable"),))
    with pytest.raises(OSError):
        answer()
    assert not rows("SELECT * FROM verified_transfers")
    assert rows("SELECT next_review_at, last_recall_score FROM chapters WHERE id = ?", chapter["id"]) == before
    with app._store._conn() as con:
        con.execute("UPDATE recalls SET md_path = ?", (path,))
    assert answer()["passed"]
    with pytest.raises(ValueError):
        answer()
    assert len(rows("SELECT * FROM verified_transfers")) == 1


def test_an_unverified_passage_gets_no_page_of_its_own(client):  # noqa: F811
    book = open_book(client)
    chapter = book["chapters"][0]
    reflect(client, chapter, "The main idea is that a check must be independent.")
    with app._store._conn() as con:
        con.execute("""UPDATE recalls SET missed_json = '[{"point": "Check it.", "quote": "Never in the book at all.", "page": 1}]'""")
    verify(chapter, "library", "I would sample them first.")
    saved = rows("SELECT * FROM verified_transfers")[0]
    assert saved["source_page"] is None
    assert f"pp. {saved['start_page']}–{saved['end_page']} · " in ideas(markdown(client, book))


def test_existing_libraries_gain_the_table_and_keep_their_records(client):  # noqa: F811
    store = app._store
    reflect(client, open_book(client)["chapters"][0], "The main idea is that a check must be independent.")
    before = rows("SELECT * FROM recalls")
    with sqlite3.connect(store.db_path) as con:
        con.execute("DROP TABLE verified_transfers")
    library.LibraryStore(store.data_dir, store.memory_dir)
    assert rows("SELECT * FROM recalls") == before and rows("SELECT * FROM verified_transfers") == []


def test_carried_question_and_answer_name_their_page_and_nothing_later(client):  # noqa: F811
    book = open_book(client)
    chapter, page = book["chapters"][0], book["chapters"][0]["start_page"]
    url = f"/api/books/{book['id']}/tomorrow"
    ask = {"chapter_id": chapter["id"], "question": "Who checks the *checker*?", "start_page": page,
           "end_page": page, "source_page": page}
    assert "Carried between sittings" not in markdown(client, book)
    saved = client.put(url, json=ask).json()["tomorrow"]
    text = markdown(client, book)
    section = text.split("## Carried between sittings")[1].split("## Sources")[0]
    assert "**Your question**\n\nWho checks the \\*checker\\*?" in section and "Still open." in section
    assert f"p. {page} · " in section and "No highlights or reflections yet" not in text

    client.patch(f"{url}/answer", json={"answer": "Someone outside.\nNever the author."}).raise_for_status()
    stored = rows("SELECT * FROM tomorrow_bookmarks")
    text = markdown(client, book)
    assert "**Your answer**\n\n> Someone outside.\n>\n> Never the author." in text and "Still open." not in text
    assert saved["quote"] and saved["quote"] not in text
    assert all(c["title"].split(". ")[-1] not in text for c in book["chapters"][1:])
    flat = pdf_text(pdf(client, book))
    assert "Who checks the *checker*?" in flat and "Never the author." in flat and "Your question" in flat
    assert rows("SELECT * FROM tomorrow_bookmarks") == stored  # exporting only reads
    assert "Who checks" not in markdown(client, open_book(client, "Predictable"))

    client.put(url, json={**ask, "question": "What drifts when nobody looks?", "origin": "ai"}).raise_for_status()
    text = markdown(client, book)
    assert "**A question Folio suggested**" in text and "Who checks" in text  # the earlier answer stays
    client.patch(f"{url}/answer", json={"answer": "I don’t remember"}).raise_for_status()
    quote = rows("SELECT * FROM tomorrow_bookmarks")[0]["quote"]
    text = markdown(client, book)
    assert "You had forgotten. The book says:" in text and quote.split("\n")[0][:40] in text and "I don’t remember" not in text
    assert "You had forgotten" in pdf_text(pdf(client, book))
    last = client.get(f"/api/books/{book['id']}/edition").json()["carried"]
    assert [c["forgot"] for c in last] == [False, True] and last[1]["quote"] == quote
