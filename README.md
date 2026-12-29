# Folio

**Finish the books you already downloaded.**

[Try Folio](https://arshgill6120--folio-web.us-east.modal.run) · [Watch the walkthrough](https://arshgill01.github.io/folio/) · [How we tested it](docs/evaluation.md)

You downloaded a book six months ago. Today you have ten minutes. Which pages can you finish before your stop, and what was happening when you put the book down?

Folio sorts a folder of PDFs, finds a stretch of pages that fits the time you have, and brings you back to the next page with a line you chose. When you want to check your memory, close the book and tell Folio what stayed with you. It opens the original page to show you the detail you missed.

Built for **Read More Books** at the Sarvam Year-End Hackathon 2026.

![Folio’s shelf, with the opening line of The Last Ferry above seven books](docs/shelf.png)

## Try a one-minute read

No sign-in, upload or microphone needed. The demo opens on *The Last Ferry*, an original four-chapter story about the evening a bridge opens and a boy buys one last ticket.

1. Open **See what was filtered**. Eleven PDFs became seven books. Check the skipped copy and the three documents you can restore.
2. Type **I have 1 minute for a ferry story**. Read page 3. The full chapter takes about two minutes at the default pace.
3. Pick **हिन्दी** and tap a paragraph. Listen to it, then **Keep this passage**. The printed page stays in place.
4. Choose **Finish for now** and go back to the library. Continue on page 4. **Previously** draws on the earlier pages. Try **Clean text** and **Aa** to change the type size, line spacing or paper colour.
5. Finish the chapter. Keep reading, or choose **What stayed with you?** Type what you remember about Babu. Follow the highlighted passage back to the PDF.
6. Open **Plan a read**. Choose a pace and see how many sittings are left. Save tomorrow’s read or add it to your calendar.

## What makes a return visit work

**A shelf you can correct.** Folio samples the front, middle and end of each PDF. Local checks look at layout, headings, metadata and repeated text. Sarvam Prism helps distinguish books from papers, slides and administrative documents. Exact copies use a full-file digest. Similar text helps detect re-saved copies during folder scans. You can restore filtered documents, hide books and identify an image-only scan with Document AI.

**A stopping point that fits.** The local ranker weighs topic, mood, exclusions and reading position. On new digital imports, SQLite full-text search can find phrases buried inside a chapter. Prism chooses from up to 180 candidates. Folio counts words on consecutive whole pages, starting where you stopped. If even the first page is too long, try a longer sitting. Scans and sparse pages use an estimate of 90 seconds per page.

**A reader that keeps the original page.** Diagrams, equations and tables remain in the PDF. Tap one paragraph for an explanation or translation, or switch to clean text. A bookmark takes you back to the passage without moving the reading position. Finishing a chapter never requires a quiz.

![Tap a paragraph for Hindi beside the original PDF](docs/reader.png)

**A memory you can check.** Speak or type a closed-book note. Folio limits the comparison to your selected pages, checks quotations against the source and highlights only verified text. For an image-only page it can verify against OCR and omit the highlight. For longer readings it samples pages across the range. A related passage from another book appears only when the connection and source quotation pass separate checks.

![A reading note beside the passage it refers to](docs/recall.png)

For nonfiction, try **20 min on reward hacking**. After reading, explain the idea in your own words. When a reading note has a missed distinction, **Test with a new situation** asks you to apply it elsewhere. Prism checks your decision, reasoning and misconceptions before extending the review interval. A reader can always go straight back to the book.

## Sarvam in Folio

| Service | Role |
|---|---|
| Prism | Library sorting, chapter selection, difficult passages, recall, transfer and cross-book relevance |
| Sarvam 105B | Missing chapter lists, reading prompts, previous-page recaps, explanations and reflections |
| Document AI | Scanned covers, contents and on-demand OCR of reading pages |
| Sarvam Translate / Mayura | Individual paragraphs and clean-text pages |
| Bulbul | Spoken recaps, translations and practice situations |
| Dictate and Saaras v4 | Spoken notes, including code-mixed speech |

The reader offers English plus Hindi, Bengali, Tamil, Telugu, Marathi, Gujarati, Kannada, Malayalam, Punjabi and Odia. Quality varies with the source language, scan and service.

## Run locally

Use Python 3.11+ and, for recorded audio, FFmpeg. The web interface has no build step.

```bash
git clone https://github.com/Arshgill01/folio.git
cd folio
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open [localhost](http://127.0.0.1:8000). Choose the folder icon to index Downloads and Documents or enter a folder path. Source files stay where they are. Folio stores its index, extracted text, covers and uploaded copies under `~/.folio` and writes Markdown notes to `~/ReadingMemory`. Override these paths with `FOLIO_DATA_DIR` and `FOLIO_MEMORY_DIR`.

Without a key, local sorting, planning, digital reading, bookmarks and typed notes work offline. Offline recall offers source text for comparison and cannot verify mastery. For live features, set `SARVAM_API_KEY` in the server environment before launch. Depending on the feature, Sarvam receives filenames, excerpts, page slices, spoken audio or notes. Use material you have permission to process. Keep local folder mode bound to your own computer.

The **hosted demo** accepts multiple PDFs up to 15 MB each. Use non-sensitive files. A browser cookie separates visitors. The server’s temporary storage can disappear on restart. The browser can restore bundled sample positions and bookmark locations. Download notes you want to keep. For a lasting personal library, run locally.

## Verify

```bash
python -m pytest -q
# Optional browser checks require Playwright and Chrome
python tests/check_ui.py
python tests/check_reading.py
# Optional live checks consume Sarvam credits
python tests/live_killtest_bilingual_margin.py
python tests/live_killtest_shelf_resonance.py
python tests/live_killtest_second_thought.py
```

The [evaluation notes](docs/evaluation.md) include the public-PDF manifests, query labels and rerun instructions. The [Modal deployment](modal_app.py) expects an existing secret named `sarvam-api-key` containing `SARVAM_API_KEY`. Deploy with `modal deploy modal_app.py`.
