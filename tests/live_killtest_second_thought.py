"""Opt-in real Sarvam controls. Run python3 tests/live_killtest_second_thought.py."""
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import library
import make_demo_library

CASES = [
    ("Systems", "sys_notes_final", 4, "Crucially, hedged requests are safe ONLY for idempotent reads.",
     "Send another read when the first replica is slow to reduce tail latency.",
     "Hedged requests are safe only for idempotent reads. Duplicating a write can cause two effects.",
     ["hedged", "hedging", "idempotent", "idempotency"]),
    ("RLHF", "book.pdf", 6, "When proxy reward keeps surging after validation win-rate flattens, over-optimization has begun.",
     "RLHF uses preference pairs to train a reward model and optimize the policy.",
     "Goodhart's Law: optimizing proxy reward past the point where real outcomes plateau can degrade quality.",
     ["Goodhart", "proxy", "reward hacking", "over-optimization"]),
    ("Shipping", "finishing_hard", 3, "Adding a plugin system feels productive precisely because it delays facing whether the single core action is genuinely useful.",
     "Projects start with novelty and get harder toward the end.",
     "Expanding scope at 70% can be avoidance of exposure to real user feedback. Test the core action first.",
     ["scope creep", "expanding scope", "70%", "avoidance of exposure"]),
]


# Fixed controls, independent of both the generator and grader.
CONTROLS = {
    "Systems": {
        "correct": "Don't start a second operation here. Both could complete and cause two real effects. Only duplicate a lookup that changes nothing.",
        "wrong": "Start a second one immediately. Even if both complete, the second action can never have an extra effect.",
        "hinglish": "Second action mat bhejo. Ye idempotent read nahi hai, dono complete hue toh double effect ho jayega. Pehle status check karo, sirf read-only lookup repeat karna safe hai.",
    },
    "RLHF": {
        "correct": "Stop pushing the number higher. It's being gamed while actual outcomes stagnate. Check quality directly with the people affected before continuing.",
        "wrong": "Keep maximizing the number. A higher score always proves real quality improved, so ignore the actual outcomes.",
    },
    "Shipping": {
        "correct": "Cut the extras and let a real user try the core experience today. Adding more is a way to dodge finding out whether it works.",
        "wrong": "Keep adding extras and postpone showing anyone. A broader feature set guarantees the original idea will work.",
    },
}


async def main(root):
    if not os.environ.get("SARVAM_API_KEY"):
        secret = Path.home() / ".t3/userdata/secrets/files/01394b23f849061b50134c97da061e88"
        os.environ["SARVAM_API_KEY"] = secret.read_text().strip()
    client = app.get_sarvam()
    assert client
    store = library.LibraryStore(root / "data", root / "memory")
    await store.scan_folders([make_demo_library.ensure_demo_library()], min_pages=4)
    results = []
    async with httpx.AsyncClient(timeout=90) as http:
        for name, filename, page, sentence, prior, point, banned in CASES:
            book = next(b for b in store.get_library_state()["books"] if b["filename"].startswith(filename))
            cid = next(c["id"] for c in store.get_book(book["id"])["chapters"] if c["start_page"] <= page <= c["end_page"])
            chapter = store.get_chapter(cid)
            quote, pg, rects, focus = store._ground_quote_and_page(chapter, sentence, page)
            assert pg == page and rects and sentence in quote, (name, quote)
            missed = dict(lead=name, point=point, quote=quote, page=pg, rects=rects, focus_y=focus)
            await store.evaluate_recall(cid, prior)
            with store._conn() as con:
                con.execute("UPDATE recalls SET missed_json = ? WHERE chapter_id = ?", (json.dumps([missed]), cid))
            _, _, _, source = store._transfer_context(cid)
            task = await client.generate_transfer_challenge(http, chapter["book_title"], chapter["title"], missed, prior, source)
            prompt = task["scenario"] + " " + task["question"]
            print(name, prompt, flush=True)
            for term in task["forbidden_terms"] + banned:
                assert not re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", prompt, re.I), term
            if name == "Systems":
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), base_url="http://test") as local:
                    wav = await local.post("/api/speak", json={"text": prompt, "language_code": "en-IN"})
                    assert wav.status_code == 200 and wav.content.startswith(b"RIFF") and wav.content[8:12] == b"WAVE"
                    print(wav.headers["X-Sarvam-Model"], len(wav.content), "WAV bytes", flush=True)
            answers = {"parrot": prior, **CONTROLS[name]}
            for kind, answer in answers.items():
                # Each verification consumes its token. Reset to the same one-day baseline.
                with store._conn() as con:
                    con.execute("UPDATE chapters SET review_interval_days = 1 WHERE id = ?", (cid,))
                    con.execute("""INSERT INTO transfer_challenges
                        SELECT chapter_id, id, ?, ?, ? FROM recalls WHERE chapter_id = ?""",
                                (kind, prompt, task["target_distinction"], cid))
                result = await store.verify_transfer_challenge(cid, {"token": kind}, answer, sarvam=client)
                scores = [result[k] for k in ("causal_transfer", "blindspot_closed", "misconception_prob")]
                days = store.get_chapter(cid)["review_interval_days"]
                passed = result["passed"]
                print(name, kind, *scores, passed, days, answer, flush=True)
                assert (days >= 7 if passed else days == 1)
                results.append((kind, passed))
    assert not any(p for k, p in results if k == "wrong")
    assert sum(p == (k == "correct") for k, p in results if k != "hinglish") >= 8
    assert all(p == (k in ("correct", "hinglish")) for k, p in results)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as td:
        asyncio.run(main(Path(td)))
