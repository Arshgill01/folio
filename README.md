# Folio

Turn the forgotten PDFs scattered across your computer into tonight's finishable 15-minute chapter — and lock what you read into long-term memory.

Built for the **Sarvam Year-End Hackathon 2026** (*Track 1: Read More Books*).

- **Live app (try now — live Sarvam APIs + PDF upload):** [arshgill6120--folio-web.us-east.modal.run](https://arshgill6120--folio-web.us-east.modal.run)
- **Demo walkthrough:** [arshgill01.github.io/folio](https://arshgill01.github.io/folio/) ([direct MP4](https://arshgill01.github.io/folio/demo.mp4))

![Folio Illustrated Shelf and Chapter Match](docs/shelf.png)

## Why Folio

Most people already own dozens of great PDF books buried inside `~/Downloads` and `~/Documents` alongside syllabi, seating plans, slide decks, arXiv preprints, duplicate downloads, and zero-text scans. Reading dies in three moments:

1. **Triage friction** — opening a cluttered folder kills the impulse to read.
2. **Re-entry friction** — picking up a book two weeks later without remembering the thread.
3. **Forgetting** — finishing a chapter passively and losing the mechanism by next week.

Folio keeps your files untouched (read-only) or accepts direct browser PDF uploads, surfaces **one finishable chapter** matched to your mood and time budget, briefs you in the margin on what came before (read or listened aloud), lets you read in English or any of **10 Indian languages**, and closes every chapter with a **60-second closed-book spoken or written recall** grounded directly onto the original PDF page with pixel-exact highlights.

![Folio Non-Punitive Recall Review with Exact PDF Highlighting](docs/recall.png)

## How It Uses Sarvam AI (7 Load-Bearing Products)

| Product | Endpoint | Exact Role in Folio |
|---|---|---|
| **Sarvam Prism** | `POST /v2/systemone` (`sarvam-prism`) | **(1) Batched library triage** (`10 PDFs × 3 decisions`, `0` output tokens): separates real books from seating plans, syllabi, slide decks, and preprints while calibrating cognitive density (`0–4`). **(2) Single-pass order-invariant `choice` chapter reranking** across up to 200 chapters (down-weighting already-completed chapters). **(3) Page crux calibration** (`<=1` high-friction paragraph per page at `>=2.4`, whisper-quiet outer margin tick). **(4) Continuous recall depth + misconception grading** AND **3-head counterfactual transfer verification** (`causal_transfer`, `blindspot_closed`, `has_misconception`). **(5) Concurrent cross-shelf syntopical resonance** gated by a strict mathematical silence gate (`worth_citing >= 0.62`, returning silence on unrelated books). |
| **Document AI** | `POST /doc-ai/v1/job/parse` | **(1) On-demand front-matter OCR rescue** (8-page slice) for zero-text scanned PDFs across English and 10 Indian languages. **(2) Clean Text reflow** inside the reader with preserved `### Page N` markers for per-page recall grounding. |
| **Sarvam 105B** | `POST /v1/chat/completions` (`sarvam-105b`) | **(1) Table-of-contents recovery** for bookmark-free PDFs (front-matter TOC skipping + monotonic heading anchoring). **(2) Curiosity hooks**, warm **Previously** margin recaps, and **spoiler-free paragraph unfolding** preserving technical anchors & negations. **(3) Non-punitive recall reflection**, **non-leaking counterfactual scenarios** (*The Second Thought*), and **cross-book bridge quotes** verified via PyMuPDF bounding boxes. |
| **Sarvam Translate (Mayura)** | `POST /translate` (`sarvam-translate:v1` / `mayura:v1`) | **(1) Tactile Bilingual Margin:** click any paragraph on the original printed PDF to unfold a reversible translation in any of 10 Indian languages right inside the margin while preserving canonical technical terms (`KL-divergence`, `idempotent`, `HTTP 429`). **(2) Page-specific Clean Text translation** updating cleanly on every page turn without 2,400-character chapter truncation. |
| **Bulbul** | `POST /text-to-speech` (`bulbul:v3` / `bulbul:v4-flash`) | **Spoken audio (`Listen`)** across *"Previously"* recaps, unfolded bilingual margin paragraphs, and *The Second Thought* counterfactual scenarios in English or any of the 10 Indian languages. |
| **Sarvam Dictate** | `POST /v2/dictate` | **60-second spoken closed-book recall & 20-second transfer answers** seeded with extracted chapter terminology (`vocab_hints`, converted via `ffmpeg` to 16 kHz mono WAV). Notes save automatically as plain YAML-frontmatter Markdown with Obsidian `[[wikilinks]]` in `~/ReadingMemory/<book>.md`. |
| **Saaras v4** | `POST /speech-to-text` (`saaras:v4`, `codemix`) | **Multilingual & Hinglish spoken recall fallback** supporting English, code-mixed Hindi-English, and all 10 Indian language codes. |

## Supported Indian Languages (10)

All 10 Indian languages are wired across reader translation (`Sarvam Translate / Mayura`), spoken margin recaps (`Bulbul`), Document AI OCR rescue, and spoken recall (`Saaras v4` / `Dictate`):

`hi-IN` (हिन्दी · Hindi) · `bn-IN` (বাংলা · Bengali) · `ta-IN` (தமிழ் · Tamil) · `te-IN` (తెలుగు · Telugu) · `mr-IN` (मराठी · Marathi) · `gu-IN` (ગુજરાતી · Gujarati) · `kn-IN` (ಕನ್ನಡ · Kannada) · `ml-IN` (മലയാളം · Malayalam) · `pa-IN` (ਪੰਜਾਬੀ · Punjabi) · `od-IN` (ଓଡ଼ିଆ · Odia)

## Quickstart

```bash
git clone https://github.com/Arshgill01/folio.git
cd folio
pip install -r requirements.txt
export SARVAM_API_KEY="your-sarvam-api-key"   # optional: deterministic offline fallback works without a key
uvicorn app:app --reload
```

Open `http://127.0.0.1:8000`.

- **Zero-setup demo library:** Folio boots immediately with a bundled copyright-clean 10-PDF folder (6 books including 1 zero-text scan, 3 non-book decoys, and 1 byte-level duplicate).
- **Upload any PDF in the browser:** Click the folder icon in the top-right → **Upload a PDF** to run live Sarvam Prism triage, chapter recovery, translation, spoken recap, and closed-book recall on your own PDF (up to 15 MB).
- **Your own Mac folders (local mode):** Click the folder icon → **Downloads & Documents on this Mac** to index your PDFs read-only without moving or renaming any files.
- **Voice dictation:** Install `ffmpeg` (`brew install ffmpeg`) to enable in-browser microphone conversion for Sarvam Dictate; typed recall works everywhere.

## Three Structural Reading Upgrades (Folio v7)

### 1. The Second Thought — Counterfactual Transfer Check
After recall, choose **Test with a new situation · 20s** on the reading note (or in Notes, or automatically from a due Memory Check). Sarvam 105B generates a non-leaking everyday dilemma testing the exact distinction you missed, Bulbul reads it aloud on demand, and one 3-head zero-token Sarvam Prism call (`causal_transfer`, `blindspot_closed`, `has_misconception`) verifies genuine causal transfer — rejecting both contradictions and Day-1 parroting while supporting English and Hinglish. Verified transfer triples the review interval (`>= 7 days`) and appends a `### Verified Transfer` block to `~/ReadingMemory/<book>.md`; unverified answers return tomorrow beside the yellow-highlighted original sentence.

### 2. Tactile Bilingual & Crux Margin + Page-Specific Translation
Keep the **original printed PDF** in front of you instead of losing spatial landmarks to a wall of machine-translated prose. PyMuPDF maps paragraph hitboxes in `<2 ms`, and one batched zero-token Prism call places at most **one** whisper-quiet `2 px` rust pencil tick in the outer margin beside a dense comprehension crux (`>= 2.4`, zero pre-highlighting on text). Click any paragraph to highlight just those lines and unfold a spoiler-free plain-language gloss or native Indian-language translation (preserving `KL-divergence`, `idempotent`, `HTTP 429`, and critical negations) inside the existing left margin — complete with Bulbul `Listen`. Clean Text translation also runs per page cleanly across page turns without 2,400-character truncation.

### 3. Syntopical Shelf Resonance (*Across your shelf*)
During recall, a concurrent zero-token Prism call scans chapters from **other** books on your shelf behind a strict **Mathematical Silence Gate (`worth_citing >= 0.62`)** so unrelated books stay completely silent. Only when a genuine structural isomorphism or counter-thesis clears both the silence gate AND deterministic PyMuPDF quote verification on Book B's PDF does Folio surface a quiet **Across your shelf** row. Clicking it swaps the right-hand evidence pane directly to **Book B's yellow-highlighted PDF page** with `Open <Book B> →`, and writes bidirectional Obsidian `[[wikilinks]]` in `~/ReadingMemory/`.

## Deploy Publicly on Modal

```bash
modal secret create sarvam-api-key SARVAM_API_KEY="$SARVAM_API_KEY"
modal deploy modal_app.py
```

With `FOLIO_PUBLIC_MODE=1`, each visitor receives an HttpOnly, SameSite=Lax `folio_sid` cookie. SQLite, covers and uploads live under `FOLIO_DATA_DIR/sessions/<sid>` and Markdown under `FOLIO_MEMORY_DIR/sessions/<sid>`. The demo PDFs are shared. Each process caches up to 32 stores. Eviction keeps files on disk. Modal's default temporary directories are container-local, so switching or recycling containers can lose access to a session.

## Architecture

- [`app.py`](app.py) — FastAPI server, per-visitor `folio_sid` session isolation in public mode, cover/page rasterization, browser PDF upload (`POST /api/upload`), spatial paragraph blocks (`GET /api/chapters/{id}/blocks`), spoiler-free bilingual unfolding (`POST /api/chapters/{id}/unfold`), page-specific 10-language translation (`POST /api/chapters/{id}/translate`), Bulbul speech (`POST /api/speak`), dictation, recall, and Second Thought transfer endpoints (`/challenge`, `/api/recall/verify`).
- [`library.py`](library.py) — SQLite store preserving reading progress & review schedules across rescans, PyMuPDF probing/TOC-page skipping/monotonic chapter anchoring, deterministic quote-to-bbox grounding, cross-book Obsidian `[[wikilink]]` export, and FSRS-inspired review spacing.
- [`sarvam.py`](sarvam.py) — Async client for Sarvam Prism, Document AI, Sarvam 105B, Sarvam Translate (Mayura), Bulbul, Sarvam Dictate, and Saaras v4.
- [`static/index.html`](static/index.html) — Zero-build single-file illustrated literary frontend.
- [`modal_app.py`](modal_app.py) — Serverless ASGI deployment on Modal (`max_containers=2`, `memory=512`, `scaledown_window=60`, `FOLIO_PUBLIC_MODE=1`).
- [`make_demo_library.py`](make_demo_library.py) — Generates the copyright-clean 10-PDF test library.

## Verification

```bash
python3 -m pytest -v
python3 tests/check_ui.py
```

Opt-in live Sarvam API kill-tests (require `SARVAM_API_KEY` and use bundled demo PDFs + temporary databases):

```bash
python3 tests/live_killtest_second_thought.py      # 9 English + Hinglish transfer & Bulbul WAV
python3 tests/live_killtest_bilingual_margin.py    # 12 bilingual unfolds + page-turn translate + Bulbul WAVs
python3 tests/live_killtest_shelf_resonance.py     # Positive cross-book grounding + negative silence-gate control
python3 tests/check_v7_integrated_e2e.py           # Full desktop + mobile live Playwright E2E
```
