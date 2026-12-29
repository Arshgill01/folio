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
    # Any other visitor's save clears it, from the volume and from this server's own disk.
    mine = tmp_path / "sessions"
    for name in (sid, "c" * 32):
        LibraryStore(mine / name, tmp_path / "session-notes" / name)
    hosted_shelf._save("c" * 32, mine / ("c" * 32), tmp_path / "session-notes" / ("c" * 32))
    assert not (tmp_path / "keep" / sid).exists() and not (mine / sid).exists()
    assert (tmp_path / "keep" / ("c" * 32)).exists() and (mine / ("c" * 32)).exists()


def test_only_the_bundled_story_keeps_its_spoken_clips(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import app as app_mod

    calls = []

    class Voice:
        async def speak_text(self, _http, text, target_language_code="en-IN"):
            calls.append(text)
            return {"audio_wav": b"RIFF" + text.encode(), "model": "bulbul:v3", "language_code": target_language_code}

    for name in ("DATA", "MEMORY", "KEEP"):
        monkeypatch.setenv(f"FOLIO_{name}_DIR", str(tmp_path / name))
    monkeypatch.setenv("FOLIO_PUBLIC_MODE", "1")
    monkeypatch.setattr(app_mod, "get_sarvam", lambda: Voice())
    (tmp_path / "KEEP").mkdir()
    story, private = "She put the bell in her shopping bag beside a green coconut", "My private diary, page one."
    for _ in range(2):
        for text in (story, private):
            r = TestClient(app_mod.app).post("/api/speak", json={"text": text, "language_code": "en-IN"})
            assert r.content == b"RIFF" + text.encode() and r.headers["content-type"] == "audio/wav"
    assert calls == [story, private, private]
    assert len(list((tmp_path / "KEEP" / "speech").iterdir())) == 1
    hosted_shelf.forget_old(tmp_path / "KEEP")
    assert len(list((tmp_path / "KEEP" / "speech").iterdir())) == 1
