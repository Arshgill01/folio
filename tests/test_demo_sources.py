"""The bundled books must be what their covers say they are."""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import pymupdf as fitz
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import library as lib_mod
import make_demo_library as demo

ORIGINALS = (
    "book.pdf",
    "sys_notes_final.pdf",
    "german_short_stories_a2.pdf",
    "finishing_hard_projects.pdf",
    "ferry.pdf",
)


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return demo.ensure_demo_library(tmp_path_factory.mktemp("samples") / "demo")


def _letters(text: str) -> str:
    text = text.translate(str.maketrans("“”‘’", "\"\"''"))
    return re.sub(r"\s+", "", text)


def test_source_file_is_complete_and_credited():
    header = demo.MEDITATIONS_TEXT.read_text(encoding="utf-8").split("=====")[0]
    for credit in ("George Long", "Little, Brown, and Company, 1889", "archive.org/details/", "wikisource.org/wiki/", "public domain"):
        assert credit in header
    books = demo._read_meditations()
    assert [n for n, _ in books] == list(demo.MEDITATIONS_OPENINGS)
    for numeral, paragraphs in books:
        assert paragraphs[0].startswith(demo.MEDITATIONS_OPENINGS[numeral])
    # Long numbers every section after the first, which shows that none is missing.
    sections = [[int(m[1]) for p in ps if (m := re.match(r"\s*(\d+)\. ", p))] for _, ps in books]
    assert [s[-1] for s in sections] == [17, 17, 16, 51, 36, 59, 75, 61, 42, 38, 39, 36]
    assert all(s == list(range(2, s[-1] + 1)) for s in sections)


def test_pdf_prints_every_word_of_the_source(folder: Path):
    with fitz.open(folder / "meditations_george_long.pdf") as doc:
        assert doc.metadata["author"] == "Marcus Aurelius"
        front = " ".join((doc[0].get_text() + doc[1].get_text()).split())
        assert "TRANSLATED BY GEORGE LONG" in front and "Little, Brown, and Company, 1889" in front
        starts = [page for _, _, page in doc.get_toc()]
        ends = [page - 1 for page in starts[1:]] + [len(doc)]
        for (numeral, paragraphs), start, end in zip(demo._read_meditations(), starts, ends, strict=True):
            body = "".join(doc[n - 1].get_text(clip=fitz.Rect(0, 60, 595, 790)) for n in range(start, end + 1))
            opening = demo.MEDITATIONS_OPENINGS[numeral]
            assert _letters(body) == _letters(f"Book {numeral}{opening}" + "".join(paragraphs))


def test_only_marcus_aurelius_is_credited_to_a_real_author(folder: Path):
    for name in ORIGINALS:
        with fitz.open(folder / name) as doc:
            assert "folio originals" in doc[0].get_text().lower()
            assert doc.metadata["author"] in ("", "Folio Originals")


def test_shelf_shows_seven_honest_books(folder: Path, tmp_path: Path):
    store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory")
    asyncio.run(store.scan_folders([folder], sarvam=None, min_pages=4, max_files=30))
    state = store.get_library_state()
    assert (len(state["books"]), len(state["filtered"]), len(state["duplicates"])) == (7, 3, 1)
    book = next(b for b in state["books"] if b["title"] == "Meditations")
    assert book["author"] == "Marcus Aurelius" and book["chapter_count"] == 12
    scan = next(b for b in state["books"] if b["needs_ocr"])
    assert not re.search("aurelius|seneca", scan["author"] or "", re.I)


def test_upgrade_replaces_only_the_invented_sample(tmp_path: Path):
    old = tmp_path / "meditations_clean.pdf"
    for line, survives in (("chasing twenty side-quests", False), ("My own notes on Marcus", True)):
        with fitz.open() as doc:
            for _ in range(6):
                doc.new_page().insert_text((72, 90), line)
            doc.save(old)
        demo._remove_invented_meditations(old)
        assert old.exists() is survives
