import asyncio
import os

import hosted_shelf
from hosted_shelf import build_seed, install_seed
from library import LibraryStore


def test_fresh_public_shelves_share_only_bundled_books(tmp_path):
    seed = tmp_path / "seed"
    asyncio.run(build_seed(seed))
    alice = LibraryStore(tmp_path / "a", tmp_path / "a-notes")
    bob = LibraryStore(tmp_path / "b", tmp_path / "b-notes")
    assert install_seed(alice, seed)
    shelf = alice.get_library_state()
    pick = shelf["featured"]["pick"]
    assert len(shelf["books"]) == 7
    assert pick["book_title"] == "The Last Ferry"
    assert alice.get_cover_path(pick["book_id"]).is_file()
    assert alice.page_counts(pick["book_id"])
    alice.finish_chapter(pick["id"])
    assert install_seed(bob, seed)
    assert not install_seed(alice, seed)
    assert alice.get_chapter(pick["id"])["completed_at"]
    assert not bob.get_chapter(pick["id"])["completed_at"]


def test_a_visitor_finds_the_same_shelf_after_the_server_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("FOLIO_KEEP_DIR", str(tmp_path / "keep"))
    sid, data, notes = "a" * 32, tmp_path / "data", tmp_path / "notes"
    store = LibraryStore(data, notes)
    with store._conn() as con:
        con.execute("CREATE TABLE marker(line TEXT)")
        con.execute("INSERT INTO marker VALUES('the bell')")
    (data / "uploads").mkdir(exist_ok=True)
    (data / "uploads" / "mine.pdf").write_bytes(b"%PDF")
    hosted_shelf._save(sid, data, notes)

    # A new server has empty disks. Another visitor must get nothing.
    fresh, other = tmp_path / "new", tmp_path / "other"
    hosted_shelf.restore(sid, fresh, tmp_path / "new-notes")
    hosted_shelf.restore("b" * 32, other, tmp_path / "other-notes")
    with LibraryStore(fresh, tmp_path / "new-notes")._conn() as con:
        assert con.execute("SELECT line FROM marker").fetchone()[0] == "the bell"
    assert (fresh / "uploads" / "mine.pdf").read_bytes() == b"%PDF"
    assert not other.exists()

    hosted_shelf.forget_old(tmp_path / "keep")
    assert (tmp_path / "keep" / sid).exists()
    os.utime(tmp_path / "keep" / sid / "seen", (0, 0))
    hosted_shelf.forget_old(tmp_path / "keep")
    assert not (tmp_path / "keep" / sid).exists()
