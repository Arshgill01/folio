"""Live Sarvam API Kill-Test for Syntopical Shelf Resonance & Mathematical Silence Gate.

Run directly:
    python3 tests/live_killtest_shelf_resonance.py

NEVER logs, prints, or commits SARVAM_API_KEY.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import library as lib_mod
import make_demo_library
import sarvam as sv

SECRET_KEY_PATH = Path("/Users/arshdeepsingh/.t3/userdata/secrets/files/01394b23f849061b50134c97da061e88")


def _load_api_key() -> str:
    key = os.environ.get("SARVAM_API_KEY", "").strip()
    if key:
        return key
    if SECRET_KEY_PATH.is_file():
        return SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
    raise RuntimeError("SARVAM_API_KEY not found in environment or local secret file.")


async def run_killtest() -> None:
    api_key = _load_api_key()
    client = sv.SarvamClient(api_key)
    demo_dir = make_demo_library.ensure_demo_library()

    with tempfile.TemporaryDirectory(prefix="folio_killtest_") as td:
        tmp = Path(td)

        # --- Full Demo Shelf Setup (live Prism triage + 105B TOC extraction, just like real Folio) ---
        full_store = lib_mod.LibraryStore(data_dir=tmp / "full_data", memory_dir=tmp / "full_mem")
        await full_store.scan_folders([demo_dir], sarvam=client, min_pages=4, max_files=30, clear_existing=True)
        full_lib = full_store.get_library_state()

        rlhf = next(b for b in full_lib["books"] if "Reinforcement Learning" in b["title"])
        rlhf_ch2 = full_store.get_book(rlhf["id"])["chapters"][1]

        shipping = next(b for b in full_lib["books"] if "Shipping Small" in b["title"])
        shipping_ch1 = full_store.get_book(shipping["id"])["chapters"][0]

        rlhf_recall = (
            "Goodhart's law means optimizing an imperfect proxy reward causes reward hacking "
            "unless constrained by KL divergence"
        )
        shipping_recall = (
            "At 70% done we invent scope like plugin systems to avoid showing the work to users"
        )

        # 1. POSITIVE CONTROL 1: RLHF Ch 2 on Full Demo Shelf
        t0 = time.perf_counter()
        res1 = await full_store.evaluate_recall(rlhf_ch2["id"], rlhf_recall, sarvam=client)
        dt1_ms = int((time.perf_counter() - t0) * 1000)
        tel1 = dict(client.last_echo_telemetry or {})

        print("\n=== POSITIVE CONTROL 1: RLHF Ch 2 (Full Demo Shelf) ===")
        print(f"Total latency: {dt1_ms} ms | timings={res1['timings']}")
        print(f"Prism telemetry: {tel1}")
        print(f"Echo: {res1['echo']}")

        assert res1["echo"] is not None, f"Positive Control 1 FAILED: echo was None (telemetry={tel1})"
        echo1 = res1["echo"]
        assert echo1["book_id"] != rlhf["id"], "Echo must bridge to a DIFFERENT book"
        assert echo1["worth_citing"] >= 0.62, f"Expected worth_citing >= 0.62, got {echo1['worth_citing']}"
        assert echo1["quote"].strip() != "", "Echo quote must be non-empty and verified on Book B PDF"
        assert len(echo1["rects"]) >= 1, "Echo must have >= 1 verified highlight rect on Book B PDF"

        # 2. POSITIVE CONTROL 2: Shipping Small Ch 1 on Full Demo Shelf
        t0 = time.perf_counter()
        res2 = await full_store.evaluate_recall(shipping_ch1["id"], shipping_recall, sarvam=client)
        dt2_ms = int((time.perf_counter() - t0) * 1000)
        tel2 = dict(client.last_echo_telemetry or {})

        print("\n=== POSITIVE CONTROL 2: Shipping Small Ch 1 (Full Demo Shelf) ===")
        print(f"Total latency: {dt2_ms} ms | timings={res2['timings']}")
        print(f"Prism telemetry: {tel2}")
        print(f"Echo: {res2['echo']}")

        # 3. MANDATORY NEGATIVE ANTI-SLOP SILENCE CONTROL: ONLY RLHF + German Short Stories
        two_dir = tmp / "two_books"
        two_dir.mkdir()
        shutil.copy2(demo_dir / "book.pdf", two_dir / "book.pdf")
        shutil.copy2(demo_dir / "german_short_stories_a2.pdf", two_dir / "german_short_stories_a2.pdf")

        neg_store = lib_mod.LibraryStore(data_dir=tmp / "neg_data", memory_dir=tmp / "neg_mem")
        await neg_store.scan_folders([two_dir], sarvam=None, min_pages=4, max_files=10, clear_existing=True)
        neg_lib = neg_store.get_library_state()
        assert len(neg_lib["books"]) == 2, f"Expected 2 books in negative control, got {len(neg_lib['books'])}"
        neg_rlhf = next(b for b in neg_lib["books"] if "Reinforcement Learning" in b["title"])
        neg_rlhf_ch2 = neg_store.get_book(neg_rlhf["id"])["chapters"][1]

        t0 = time.perf_counter()
        res_neg = await neg_store.evaluate_recall(neg_rlhf_ch2["id"], rlhf_recall, sarvam=client)
        dt_neg_ms = int((time.perf_counter() - t0) * 1000)
        tel_neg = dict(client.last_echo_telemetry or {})

        print("\n=== NEGATIVE ANTI-SLOP SILENCE CONTROL: RLHF + German Stories ONLY ===")
        print(f"Total latency: {dt_neg_ms} ms | timings={res_neg['timings']} | depth={res_neg['depth_score']}")
        print(f"Prism telemetry: {tel_neg}")
        print(f"Echo: {res_neg['echo']}")

        assert res_neg["echo"] is None, (
            f"NEGATIVE CONTROL FAILED! Unrelated books produced an echo: {res_neg['echo']} (telemetry={tel_neg})"
        )

        # Print clean summary table
        print("\n=== KILL-TEST SUMMARY ===")
        for label, dt_ms, res, tel in [
            ("Pos 1 (RLHF -> Full Shelf)", dt1_ms, res1, tel1),
            ("Pos 2 (Shipping Small -> Full Shelf)", dt2_ms, res2, tel2),
            ("Neg Control (RLHF -> German Only)", dt_neg_ms, res_neg, tel_neg),
        ]:
            e = res["echo"]
            book_b = f"{e['book_title']} / {e['chapter_title']}" if e else "SILENT (None)"
            rects_n = len(e["rects"]) if e else 0
            print(
                f"- {label}: worth_citing={tel.get('worth_citing')} | kind={tel.get('bridge_kind')} | "
                f"bridge={book_b} | rects={rects_n} | total={dt_ms}ms (prism_echo={tel.get('elapsed_ms')}ms)"
            )
        print("\nALL LIVE SARVAM KILL-TEST GATES PASSED!")


if __name__ == "__main__":
    asyncio.run(run_killtest())
