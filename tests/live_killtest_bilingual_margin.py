"""Live Sarvam API kill-test for Worktree 2: Tactile Bilingual & Crux Margin + Page-Specific Translation Fix.

Exercises REAL live Sarvam Prism (/v2/systemone), Sarvam 105B (/v1/chat/completions),
Sarvam Translate (/translate), and Sarvam Bulbul TTS (/text-to-speech) across:
  1. Designing Predictable Systems p.4 ("ONLY for idempotent reads")
  2. Reinforcement Learning from Human Feedback p.5 (KL-divergence / Goodhart's Law) + p.6 (>2,400 chars in book)
  3. Kurze Geschichten für den Abend p.3 (German narrative passage)
across en-IN, hi-IN (Hindi), ta-IN (Tamil), and bn-IN (Bengali).

NEVER prints, logs, or persists SARVAM_API_KEY.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

import pymupdf as fitz
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import library as lib_mod

DEFAULT_SECRET_FILE = Path("/Users/arshdeepsingh/.t3/userdata/secrets/files/01394b23f849061b50134c97da061e88")

ONLY_MARKERS: dict[str, tuple[str, ...]] = {
    "en-IN": ("only", "exclusively", "solely", "unless"),
    "hi-IN": ("केवल", "सिर्फ", "सिर्फ़", "मात्र", " ही ", "जब तक", "only"),
    "ta-IN": ("மட்டுமே", "மட்டும்", "தவிர", "அல்லாத", "only"),
    "bn-IN": ("শুধুমাত্র", "কেবল", "কেবলমাত্র", "শুধু", "ছাড়া", "না হলে", "only"),
}


def _ensure_live_key() -> None:
    if os.environ.get("SARVAM_API_KEY", "").strip():
        return
    secret_path = Path(os.environ.get("SARVAM_SECRET_FILE", str(DEFAULT_SECRET_FILE)))
    if not secret_path.is_file():
        raise RuntimeError("SARVAM_API_KEY is not set in environment and local secret file was not found.")
    key = secret_path.read_text(encoding="utf-8").strip()
    if not key:
        raise RuntimeError("SARVAM_API_KEY secret file is empty.")
    os.environ["SARVAM_API_KEY"] = key


def _has_indic_script(text: str, lang_code: str) -> bool:
    if lang_code == "hi-IN":
        return any("\u0900" <= ch <= "\u097F" for ch in text)
    if lang_code == "bn-IN":
        return any("\u0980" <= ch <= "\u09FF" for ch in text)
    if lang_code == "ta-IN":
        return any("\u0B80" <= ch <= "\u0BFF" for ch in text)
    return True


def main() -> None:
    _ensure_live_key()

    with tempfile.TemporaryDirectory() as td:
        store = lib_mod.LibraryStore(data_dir=Path(td) / "folio_data", memory_dir=Path(td) / "ReadingMemory")
        app_mod._store = store
        client = TestClient(app_mod.app)

        lib = client.get("/api/library").json()
        assert lib["live_api_configured"] is True, "Live SARVAM_API_KEY not detected by /api/library"

        books = lib["books"]
        sys_book = next(b for b in books if "Predictable Systems" in b["title"])
        rlhf_book = next(b for b in books if "Reinforcement Learning" in b["title"])
        de_book = next(b for b in books if "Kurze Geschichten" in b["title"])

        sys_chs = client.get(f"/api/books/{sys_book['id']}").json()["chapters"]
        rlhf_chs = client.get(f"/api/books/{rlhf_book['id']}").json()["chapters"]
        de_chs = client.get(f"/api/books/{de_book['id']}").json()["chapters"]

        sys_ch1 = next(c for c in sys_chs if c["start_page"] <= 4 <= c["end_page"])
        rlhf_ch2 = next(c for c in rlhf_chs if c["start_page"] <= 5 <= c["end_page"])
        de_ch1 = next(c for c in de_chs if c["start_page"] <= 3 <= c["end_page"])

        print("\n=== 1. Spatial Paragraph Blocks + Live Zero-Token Sarvam Prism Crux Scoring ===")
        passages = [
            ("Predictable Systems p.4", sys_ch1["id"], 4, "idempotent"),
            ("RLHF p.5", rlhf_ch2["id"], 5, "KL-divergence"),
            ("Kurze Geschichten p.3", de_ch1["id"], 3, "München"),
        ]
        selected_blocks: list[tuple[str, str, int, dict]] = []

        for label, ch_id, pg, needle in passages:
            r_blk = client.get(f"/api/chapters/{ch_id}/blocks?page={pg}")
            assert r_blk.status_code == 200, f"/blocks failed on {label}: {r_blk.text}"
            bdata = r_blk.json()
            blks = bdata["blocks"]
            assert len(blks) >= 1, f"Expected >=1 body block on {label}"
            cruxes = [b for b in blks if b["is_crux"]]
            assert len(cruxes) <= 1, f"Anti-Slop Rule 5 violation: {len(cruxes)} cruxes on {label}"
            for b in blks:
                assert 0.0 <= b["x"] <= 100.0 and 0.0 <= b["y"] <= 100.0
                assert 1.0 <= b["w"] <= 100.0 and 0.8 <= b["h"] <= 100.0
                assert len(b["text"]) >= 35
                # Must never pick an all-caps running header
                assert b["text"].upper() != b["text"], f"Running header leaked into blocks: {b['text']}"
                if b["is_crux"]:
                    assert b["friction"] >= 2.4, f"Crux marked below 2.4 threshold: {b['friction']}"

            target_blk = next((b for b in blks if needle.lower() in b["text"].lower()), blks[0])
            selected_blocks.append((label, ch_id, pg, target_blk))
            crux_desc = f"idx={cruxes[0]['idx']} (friction={cruxes[0]['friction']:.2f})" if cruxes else "none (<2.4 silence gate)"
            print(f"  [PASS] {label:<26} | blocks={len(blks)} | crux={crux_desc} | mode={bdata['mode']} ({bdata['elapsed_ms']}ms)")

        # Explicitly verify RLHF p.5 Prism picked a substantive technical paragraph (not a header!)
        rlhf_p5_blocks = client.get(f"/api/chapters/{rlhf_ch2['id']}/blocks?page=5").json()["blocks"]
        rlhf_p5_crux = [b for b in rlhf_p5_blocks if b["is_crux"]]
        assert len(rlhf_p5_crux) == 1, "Expected 1 technical crux on RLHF p.5"
        assert any(k in rlhf_p5_crux[0]["text"] for k in ("KL", "pi_ref", "Goodhart")), (
            f"Unexpected crux block on RLHF p.5: {rlhf_p5_crux[0]['text']}"
        )

        print("\n=== 2. Live Bilingual & Crux Unfolding (3 Passages x en-IN + hi-IN + ta-IN + bn-IN = 12 Live Unfolds) ===")
        summary_rows: list[dict[str, str]] = []
        hindi_spoken_sample = ""
        tamil_spoken_sample = ""

        for label, ch_id, pg, blk in selected_blocks:
            for lang in ("en-IN", "hi-IN", "ta-IN", "bn-IN"):
                r_unf = client.post(
                    f"/api/chapters/{ch_id}/unfold",
                    json={
                        "page": pg,
                        "block_idx": blk["idx"],
                        "paragraph_text": blk["text"],
                        "language_code": lang,
                    },
                )
                assert r_unf.status_code == 200, f"/unfold failed on {label} ({lang}): {r_unf.text}"
                ud = r_unf.json()
                combined = f"{ud['translated_paragraph']} {ud['gloss']}"
                assert len(ud["gloss"]) >= 20, f"Empty gloss on {label} ({lang})"
                if lang != "en-IN":
                    assert len(ud["translated_paragraph"]) >= 20, f"Missing translated_paragraph on {label} ({lang})"
                    assert _has_indic_script(ud["translated_paragraph"], lang), f"Missing {lang} script in translation"
                    assert _has_indic_script(ud["gloss"], lang), f"Missing {lang} script in gloss"

                # Verify canonical technical terms & strict ONLY condition survive intact
                term_check = "n/a (narrative)"
                if "Predictable Systems" in label:
                    assert "idempotent" in combined.lower(), f"'idempotent' lost in {lang}: {combined}"
                    assert any(m in combined.lower() for m in ONLY_MARKERS[lang]), (
                        f"Strict 'ONLY' qualification lost in {lang}: {combined}"
                    )
                    term_check = "idempotent + ONLY intact"
                    if lang == "hi-IN":
                        hindi_spoken_sample = ud["spoken_text"]
                elif "RLHF" in label:
                    assert "kl" in combined.lower(), f"'KL' lost in {lang}: {combined}"
                    term_check = "KL intact"
                    if lang == "ta-IN":
                        tamil_spoken_sample = ud["spoken_text"]
                else:
                    # German story: ensure platform/train/Munich meaning translated cleanly (not left empty)
                    if lang == "en-IN":
                        assert len(ud["translated_paragraph"]) >= 20, "Expected English rendering for German passage in en-IN"
                    term_check = f"anchors={','.join(ud['anchor_terms'][:2])}"

                row = {
                    "passage": label,
                    "lang": lang,
                    "model": ud["model"],
                    "ms": f"{ud['elapsed_ms']}ms",
                    "check": term_check,
                    "sample": (ud["translated_paragraph"] or ud["gloss"])[:72].replace("\n", " ") + "…",
                }
                summary_rows.append(row)
                print(f"  [PASS] {label:<25} | {lang:<5} | {ud['elapsed_ms']:>4}ms | {term_check:<24} | {row['sample']}")

        print("\n=== 3. Page-Specific /translate Fix (RLHF Page 5 vs Page 6 > char 2,400) ===")
        tr5 = client.post(
            f"/api/chapters/{rlhf_ch2['id']}/translate",
            json={"target_language": "hi-IN", "source_language": "en-IN", "page": 5},
        )
        tr6 = client.post(
            f"/api/chapters/{rlhf_ch2['id']}/translate",
            json={"target_language": "hi-IN", "source_language": "en-IN", "page": 6},
        )
        assert tr5.status_code == 200 and tr6.status_code == 200
        hi5 = tr5.json()["translated_text"]
        hi6 = tr6.json()["translated_text"]
        assert hi5 != hi6, "Page 5 and Page 6 returned identical Hindi translation!"
        assert _has_indic_script(hi5, "hi-IN") and _has_indic_script(hi6, "hi-IN")
        assert "KL" in hi5, f"Expected KL on RLHF p.5 Hindi translation: {hi5[:160]}"
        assert "DPO" in hi6 or "PPO" in hi6, f"Expected DPO/PPO on RLHF p.6 Hindi translation: {hi6[:160]}"
        # Ensure p.5 concepts didn't bleed into p.6 and vice-versa
        assert "DPO" not in hi5, "DPO from Page 6 leaked into Page 5 translation!"
        print(f"  [PASS] RLHF p.5 hi-IN ({tr5.json()['elapsed_ms']}ms, {len(hi5)} chars): {hi5[:88].replace(chr(10), ' ')}…")
        print(f"  [PASS] RLHF p.6 hi-IN ({tr6.json()['elapsed_ms']}ms, {len(hi6)} chars): {hi6[:88].replace(chr(10), ' ')}…")

        # Explicit >2,400-char chapter offset test: build a 5-page chapter where Page 5 sits past char 3,200
        long_doc = fitz.open()
        for p_idx in range(1, 5):
            pg = long_doc.new_page(width=595, height=842)
            filler = (
                f"Section {p_idx} discusses queue stability and request batching under steady load. "
                "Bounded worker pools prevent memory exhaustion during traffic bursts while keeping median response times predictable. "
            ) * 5
            pg.insert_textbox(fitz.Rect(64, 92, 531, 740), filler, fontsize=11.5, fontname="tiro")
        pg5 = long_doc.new_page(width=595, height=842)
        late_passage = (
            "By Little's Law, unbounded queues inflate wait time for every caller behind the pileup. "
            "Healthy services enforce explicit backpressure and fail fast with HTTP 429 before memory exhausts."
        )
        pg5.insert_textbox(fitz.Rect(64, 92, 531, 420), late_passage, fontsize=12, fontname="tiro")
        long_pdf_bytes = long_doc.tobytes(deflate=True)
        long_doc.close()

        up_res = client.post("/api/upload", files={"file": ("long_chapter_test.pdf", long_pdf_bytes, "application/pdf")})
        assert up_res.status_code == 200, f"Upload failed: {up_res.text}"
        up_ch = up_res.json()["book"]["chapters"][-1]
        tr_late = client.post(
            f"/api/chapters/{up_ch['id']}/translate",
            json={"target_language": "hi-IN", "source_language": "en-IN", "page": 5},
        )
        assert tr_late.status_code == 200
        late_hi = tr_late.json()["translated_text"]
        assert _has_indic_script(late_hi, "hi-IN")
        assert "HTTP 429" in late_hi, f"Expected HTTP 429 preserved past char 2,400 on page 5: {late_hi}"
        print(f"  [PASS] >2,400-char offset Page 5 hi-IN ({tr_late.json()['elapsed_ms']}ms): {late_hi[:92].replace(chr(10), ' ')}…")

        print("\n=== 4. Live Sarvam Bulbul TTS (/api/speak) on Unfolded Hindi & Tamil Margin Text ===")
        for lang_code, sample_txt in [("hi-IN", hindi_spoken_sample), ("ta-IN", tamil_spoken_sample)]:
            assert len(sample_txt) >= 20
            sp = client.post("/api/speak", json={"text": sample_txt, "language_code": lang_code})
            assert sp.status_code == 200, f"Bulbul /api/speak failed for {lang_code}: {sp.text}"
            wav = sp.content
            assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) > 8000, (
                f"Invalid WAV header or length ({len(wav)} bytes) for {lang_code}"
            )
            print(
                f"  [PASS] Bulbul TTS {lang_code} | model={sp.headers.get('x-sarvam-model')} | "
                f"bytes={len(wav)} | header={wav[:4].decode()}..{wav[8:12].decode()}"
            )

        print("\nALL LIVE SARVAM KILL-TEST GATES PASSED (100%).")


if __name__ == "__main__":
    main()
