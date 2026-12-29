"""The hosted demo's shelves: samples indexed at image build time, and each visitor's shelf kept between visits."""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from functools import lru_cache
from pathlib import Path

import fitz

from library import LibraryStore
from make_demo_library import ensure_demo_library

SEED = Path("/root/folio-seed")


async def build_seed(folder: Path):
    folder.mkdir(exist_ok=False)
    seed = LibraryStore(folder, folder / "notes")
    await seed.scan_folders([ensure_demo_library()], min_pages=4, max_files=30, sarvam=None)
    if not seed.count_books():
        raise RuntimeError("No sample books found")


def install_seed(store: LibraryStore, folder: Path = SEED) -> bool:
    db = folder / "library.db"
    if not db.is_file() or store.count_books():
        return False
    for cover in (folder / "covers").glob("*.jpg"):
        shutil.copyfile(cover, store.covers_dir / cover.name)
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as source, store._conn() as target:
        source.backup(target)
    return True


# A visit runs on local disk. A copy goes to a mounted volume so tomorrow's visit finds the same shelf.
KEEP_DAYS = 7
_timers: dict[str, threading.Timer] = {}
_copying = threading.Lock()


def _keep_dir() -> Path | None:
    folder = os.environ.get("FOLIO_KEEP_DIR", "")
    return Path(folder) if folder else None


def _mirror(source: Path, target: Path) -> None:
    for item in source.rglob("*"):
        if not item.is_file() or item.name.startswith("library.db"):
            continue
        copy, stat = target / item.relative_to(source), item.stat()
        if not copy.is_file() or copy.stat().st_size != stat.st_size or copy.stat().st_mtime < stat.st_mtime:
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, copy)


def _save(sid: str, data: Path, notes: Path) -> None:
    kept = _keep_dir() / sid
    try:
        with _copying:
            _mirror(data, kept / "data")
            _mirror(notes, kept / "notes")
            (kept / "data").mkdir(parents=True, exist_ok=True)
            fresh = kept / "data" / "library.db.new"
            fresh.unlink(missing_ok=True)
            source, target = sqlite3.connect(data / "library.db"), sqlite3.connect(fresh)
            try:
                source.backup(target)
            finally:
                source.close()
                target.close()
            fresh.replace(kept / "data" / "library.db")
            (kept / "seen").write_text(str(time.time()))
            for old in forget_old(_keep_dir()):
                shutil.rmtree(data.parent / old, ignore_errors=True)
                shutil.rmtree(notes.parent / old, ignore_errors=True)
    except (OSError, sqlite3.Error):
        logging.exception("Could not keep a visitor's shelf")


def keep(sid: str, data: Path, notes: Path) -> None:
    """Copy a changed shelf once the reader pauses, so a page turn never waits for it."""
    if not _keep_dir():
        return
    if sid in _timers:
        _timers[sid].cancel()
    _timers[sid] = threading.Timer(3, _save, (sid, data, notes))
    _timers[sid].daemon = True
    _timers[sid].start()


def restore(sid: str, data: Path, notes: Path) -> None:
    folder = _keep_dir()
    if not folder or (data / "library.db").exists() or not (folder / sid / "data" / "library.db").is_file():
        return
    try:
        shutil.copytree(folder / sid / "data", data, dirs_exist_ok=True)
        if (folder / sid / "notes").is_dir():
            shutil.copytree(folder / sid / "notes", notes, dirs_exist_ok=True)
    except OSError:
        logging.exception("Could not restore a visitor's shelf")
        shutil.rmtree(data, ignore_errors=True)


def forget_old(folder: Path) -> list[str]:
    old = [seen.parent for seen in folder.glob("*/seen") if time.time() - seen.stat().st_mtime > KEEP_DAYS * 86400]
    for shelf in old:
        shutil.rmtree(shelf, ignore_errors=True)
    return [shelf.name for shelf in old]


@lru_cache(maxsize=1)
def _story() -> str:
    with fitz.open(ensure_demo_library() / "ferry.pdf") as doc:
        words = [page.get_text() for page in doc]
    hindi = Path(__file__).parent / "samples" / "the_last_ferry.hi.translation.json"
    words += [str(line) for pair in json.loads(hindi.read_text())["paragraphs"] for line in (pair["source"], pair["text"])]
    return " ".join(" ".join(words).split())


def speech_file(text: str, language: str) -> Path | None:
    """Where a line of the bundled story is kept once spoken. Nothing from a visitor's own books is kept here."""
    line = " ".join(text.split())
    if not _keep_dir() or line not in _story():
        return None
    return _keep_dir() / "speech" / f"{hashlib.sha256(f'{language} {line}'.encode()).hexdigest()}.wav"


if __name__ == "__main__":
    asyncio.run(build_seed(SEED))
