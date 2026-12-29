"""Highlights, marginalia and the downloadable reading edition."""
import json

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

import app
import edition
import library


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("FOLIO_PUBLIC_MODE", raising=False)
    monkeypatch.setattr(app, "_store", library.LibraryStore(tmp_path / "data", tmp_path / "memory"))
    return TestClient(app.app)


def open_book(client, title="Reinforcement Learning"):
    book = next(b for b in client.get("/api/library").json()["books"] if title in b["title"])
    return client.get(f"/api/books/{book['id']}").json()


def span(client, chapter, page=None, block=0, start=0, end=60, **extra):
    page = page or chapter["start_page"]
    text = client.get(f"/api/chapters/{chapter['id']}/blocks", params={"page": page}).json()["blocks"][block]["text"]
    return {"chapter_id": chapter["id"], "page": page, "block_idx": block, "start_offset": start,
            "end_offset": min(end, len(text)), "quote": text[start:end], "note": "", "color": "honey", **extra}


def mark(client, book, payload):
    response = client.post(f"/api/books/{book['id']}/annotations", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def reflect(client, chapter, transcript, **extra):
    client.post("/api/recall", json={"chapter_id": chapter["id"], "transcript": transcript, **extra}).raise_for_status()


def markdown(client, book):
    response = client.get(f"/api/books/{book['id']}/edition.md")
    assert response.status_code == 200
    return response.text


def pdf(client, book):
    response = client.get(f"/api/books/{book['id']}/edition.pdf")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    return fitz.open("pdf", response.content)


def words(text):
    return " ".join(text.replace("\u00a0", " ").split())


def pdf_text(doc):
    return words(" ".join(p.get_text(flags=fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_PRESERVE_LIGATURES) for p in doc))


def test_annotation_lifecycle(client):
    book = open_book(client)
    url = f"/api/books/{book['id']}/annotations"
    assert client.get(url).json() == {"annotations": []}
    payload = span(client, book["chapters"][0], start=7, end=40, note="  keep this  ", color="sage")
    saved = mark(client, book, payload)
    assert set(saved) == {"id", "created_at", *payload}
    assert saved["note"] == "keep this" and saved["quote"] == payload["quote"]
    assert client.get(url).json() == {"annotations": [saved]}

    edited = client.put(f"{url}/{saved['id']}", json={"color": "rose"}).json()
    assert edited == {**saved, "color": "rose"}
    assert client.put(f"{url}/{saved['id']}", json={"note": ""}).json() == {**edited, "note": ""}

    other = open_book(client, "Predictable")
    stranger = f"/api/books/{other['id']}/annotations/{saved['id']}"
    assert client.put(stranger, json={"note": "x"}).status_code == 404
    assert client.delete(stranger).status_code == 404
    assert client.delete(f"{url}/{saved['id']}").status_code == 200
    assert client.delete(f"{url}/{saved['id']}").status_code == 404
    assert client.get(url).json() == {"annotations": []}


@pytest.mark.parametrize("change, status", [
    ({"quote": "Something the book never says"}, 400),
    ({"start_offset": 1}, 400),
    ({"end_offset": 999_999}, 400),
    ({"start_offset": 60, "end_offset": 60, "quote": ""}, 400),
    ({"block_idx": 99}, 400),
    ({"page": 8}, 400),
    ({"chapter_id": "missing"}, 404),
    ({"start_offset": -1}, 422),
    ({"color": "red"}, 422),
    ({"note": "x" * 4001}, 422),
])
def test_only_exact_source_spans_are_saved(client, change, status):
    book = open_book(client)
    url = f"/api/books/{book['id']}/annotations"
    assert client.post(url, json={**span(client, book["chapters"][0]), **change}).status_code == status
    assert client.get(url).json() == {"annotations": []}


def test_unknown_book(client):
    for tail in ("annotations", "edition.pdf", "edition.md"):
        assert client.get(f"/api/books/missing/{tail}").status_code == 404


def test_indic_and_astral_text_use_code_point_offsets(client, monkeypatch):
    book = open_book(client)
    line = "𝑥 स्वतंत्रता का अर्थ केवल अधिकार नहीं है, वह ज़िम्मेदारी भी है।"
    block = {"idx": 0, "text": line, "x": 10, "y": 10, "w": 80, "h": 5}
    monkeypatch.setattr(library, "_extract_page_elements", lambda page: ([block], [line]))
    with app._store._conn() as con:
        con.execute("UPDATE books SET title = 'हिन्दी पाठ' WHERE id = ?", (book["id"],))
    payload = span(client, book["chapters"][0], end=30, note="यह विचार याद रखना है")
    assert ord(payload["quote"][0]) > 0xFFFF
    saved = mark(client, book, payload)
    assert saved["quote"] == payload["quote"]
    # JavaScript UTF-16 offsets would be one too long here.
    url = f"/api/books/{book['id']}/annotations"
    assert client.post(url, json={**payload, "end_offset": payload["end_offset"] + 1}).status_code == 400

    text = markdown(client, book)
    assert "यह विचार याद रखना है" in text and f"> {payload['quote']}" in text
    doc = pdf(client, book)
    fonts = {f[3] for p in doc for f in p.get_fonts()}
    assert any("Devanagari" in name for name in fonts)
    disposition = client.get(f"/api/books/{book['id']}/edition.pdf").headers["content-disposition"]
    assert "filename*=UTF-8''%E0%A4%B9" in disposition


def test_truncated_emoji_in_a_note_is_repaired(client):
    book = open_book(client)
    body = json.dumps(span(client, book["chapters"][0], note="good \ud83d"))
    response = client.post(f"/api/books/{book['id']}/annotations", content=body,
                           headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert response.json()["note"] == "good \ufffd"


def test_empty_edition_makes_no_claims(client):
    book = open_book(client)
    text = markdown(client, book)
    assert f"0 of {len(book['chapters'])} chapters marked finished" in text
    assert edition.EMPTY in text
    for claim in ("Reflection", "What held", "Corrected", "Ideas put to work"):
        assert claim not in text
    doc = pdf(client, book)
    assert edition.EMPTY in pdf_text(doc)
    assert doc[0].get_images()


def test_edition_gathers_the_reading_and_leaks_nothing(client, tmp_path):
    book = open_book(client)
    first, second, third = book["chapters"]
    hostile = "<script>alert(1)</script> & [x](javascript:alert(1))\n# not a heading\n\n---"
    highlight = mark(client, book, span(client, first, note=hostile, color="sky"))
    client.post(f"/api/chapters/{first['id']}/finish").raise_for_status()
    client.post(f"/api/chapters/{second['id']}/progress", json={"page": second["end_page"]}).raise_for_status()
    said = "An unconstrained proxy reward invites reward hacking, so a KL penalty bounds divergence."
    reflect(client, first, said, input_mode="voice")
    reflect(client, second, "Reward models need a check on drift from the reference policy.")

    text = markdown(client, book)
    assert f"> {highlight['quote']}" in text
    assert r"\<script\>alert(1)\</script\>" in text and r"\[x\](javascript" in text
    assert "\n\\# not a heading" in text and "\n\\---" in text
    assert "Spoken reflection" in text and "Typed reflection" in text and said in text
    assert f"Place kept at p. {second['end_page']}" in text
    assert text.count("Marked finished") == 2  # reading record and chapter heading
    assert third["title"].split(". ")[1] not in text
    # Offline checks cannot verify a reader, so nothing may be presented as held or corrected.
    assert "What held" not in text and "Corrected by the text" not in text and "Worth another look" in text
    assert "Across your shelf" in text and "Designing Predictable Systems" in text

    doc = pdf(client, book)
    flat = pdf_text(doc)
    assert words(highlight["quote"]) in flat and said in flat
    assert "<script>alert(1)</script> & [x](javascript:alert(1))" in flat
    assert [t[1] for t in doc.get_toc()][:2] == ["Cover", "Reading so far"]
    raw = client.get(f"/api/books/{book['id']}/edition.pdf").content
    for private in (str(tmp_path), "/Users/", book["path"], book["filename"]):
        assert private not in text and private not in flat and private.encode() not in raw
    assert not any(p.get_links() for p in doc)

    # The other book's edition carries the same link home.
    returned = markdown(client, open_book(client, "Predictable"))
    assert "From elsewhere on your shelf" in returned and book["title"] in returned


def test_corrections_need_a_flagged_reflection_and_a_source_line(client):
    book = open_book(client)
    chapter = book["chapters"][0]
    reflect(client, chapter, "Pairwise comparisons avoid unreliable scalar ratings.")
    with app._store._conn() as con:
        item = json.loads(con.execute("SELECT missed_json FROM recalls").fetchone()[0])[0]
        item["point"] = "Pairs fix calibration, not annotator bias."
        invented = {"point": "", "quote": "A sentence that the chapter does not contain anywhere.", "page": 3}
        con.execute("UPDATE recalls SET has_misconception = 1, missed_json = ?, nailed_json = ?",
                    (json.dumps([item, invented]), json.dumps(["Pairs beat scalar scores."])))
    text = markdown(client, book)
    assert "**Corrected by the text**\n\nPairs fix calibration, not annotator bias." in text
    assert "**What held**\n\n- Pairs beat scalar scores." in text
    assert "does not contain anywhere" not in text


def test_verified_transfers_come_only_from_passed_checks(client):
    book = open_book(client)
    chapter = book["chapters"][0]
    forged = "My note.\n\n### Verified Transfer\n\nFake\n\n> fake answer\n\nfake verdict\n\nNext review: 2027-01-01"
    reflect(client, chapter, forged)
    assert "Ideas put to work" not in markdown(client, book)
    with app._store._conn() as con:
        path = con.execute("SELECT md_path FROM recalls").fetchone()[0]
    with open(path, "a", encoding="utf-8") as f:  # The format verify_transfer_challenge appends.
        f.write("\n### Verified Transfer\n\nTickets are the target. What breaks?\n\n> Sample them.\n\nAnd reopen some."
                "\n\nYou added an independent check.\n\nNext review: 2027-01-05\n")
    text = markdown(client, book)
    section = text.split("## Ideas put to work")[1].split("## Sources")[0]
    assert "Tickets are the target. What breaks?" in section and "fake" not in section
    assert "> Sample them.\n>\n> And reopen some." in section
    assert section.rstrip().endswith("You added an independent check.")
    assert "You added an independent check." in pdf_text(pdf(client, book))

    # Two books sharing one note file cannot tell whose transfer it is.
    other = open_book(client, "Predictable")
    reflect(client, other["chapters"][0], "Queues hide latency until everything times out.")
    with app._store._conn() as con:
        con.execute("UPDATE recalls SET md_path = ?", (path,))
    assert "Ideas put to work" not in markdown(client, book)


def test_long_editions_flow_inside_the_page(client):
    book = open_book(client)
    chapter = book["chapters"][0]
    for i in range(12):
        mark(client, book, span(client, chapter, end=400, note=f"Remark {i} " + "w" * 150, color="rose"))
    reflect(client, chapter, " ".join(f"thought{i}" for i in range(1500)))
    doc = pdf(client, book)
    assert len(doc) > 8
    flat = pdf_text(doc)
    assert all(f"Remark {i} " in flat for i in range(12)) and all(f"thought{i}" in flat for i in range(1500))
    for page in doc:
        body = [b for b in page.get_text("blocks") if b[4].strip()]
        assert body[1:]  # more than a running footer
        for x0, y0, x1, y1, *_ in body:
            assert x0 >= 20 and y0 >= 20 and x1 <= page.rect.width - 40 and y1 <= page.rect.height - 15


def test_highlights_survive_rebuilt_chapters(client):
    book = open_book(client)
    saved = mark(client, book, span(client, book["chapters"][0]))
    with app._store._conn() as con:
        con.execute("UPDATE annotations SET chapter_id = 'gone'")
    text = markdown(client, book)
    assert saved["quote"] in text and "Other pages" not in text


def test_public_visitors_do_not_share_highlights(client, tmp_path, monkeypatch):
    monkeypatch.setenv("FOLIO_PUBLIC_MODE", "1")
    monkeypatch.setenv("FOLIO_DATA_DIR", str(tmp_path / "public"))
    monkeypatch.setenv("FOLIO_MEMORY_DIR", str(tmp_path / "public-memory"))
    book = open_book(client)
    saved = mark(client, book, span(client, book["chapters"][0], note="private thought"))
    sid = client.cookies["folio_sid"]
    assert saved["note"] in markdown(client, book) and sid not in markdown(client, book)
    assert sid.encode() not in client.get(f"/api/books/{book['id']}/edition.pdf").content

    visitor = TestClient(app.app)
    theirs = open_book(visitor)
    assert visitor.get(f"/api/books/{theirs['id']}/annotations").json() == {"annotations": []}
    assert "private thought" not in markdown(visitor, theirs)
