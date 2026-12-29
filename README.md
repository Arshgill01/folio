# Folio

**Finish the books you already downloaded.**

[Try Folio](https://arshgill6120--folio-web.us-east.modal.run) · [Watch the film](https://arshgill01.github.io/folio/) · [How we tested it](docs/evaluation.md)

Every January we promise to read more books. So we download another one, and for about a minute that feels like reading.

Folio starts with the books already on your computer. It finds them among the slides and bank statements, picks a few pages you have time for tonight, and gives you a reason to come back tomorrow. When you reach the last page, you keep more than a finished book: the lines you marked, what you said about them, and what you forgot.

Built for **Read More Books** at the Sarvam Year-End Hackathon 2026.

![Folio's shelf, bound in the cloth of the book being read](docs/shelf.png)

## Finish a book in ten minutes

No sign-in, upload or microphone needed. The sample shelf opens on *The Last Ferry*, an original story in four short chapters. It takes about five minutes to read, and it has an ending.

1. **Read chapter.** On a phone it opens as clean text. On a laptop you get the original page. Press the speaker and Folio reads aloud, lighting each sentence.
2. **Pick हिन्दी** and tap a paragraph. The Hindi sits beside the line you tapped.
3. **Mark something.** Tap a paragraph on the page, or select a few words in clean text. Choose a colour, write in the margin.
4. **Finish the chapter.** Folio leaves a question from the pages you just read. Go back to the library and it is waiting there.
5. **Come back and answer it.** If you've forgotten, it shows you the line. Remember the bell. You'll need it in chapter three.
6. **Reach the last page.** The book closes, and you can keep your own edition of it.

Then try **how to deal with annoying people** and see what Marcus Aurelius says, or add your own PDFs and EPUBs.

## What it does

**Finds the books.** Folio samples the front, middle and end of each file. Local checks look at layout, headings, metadata and repeated text, and Sarvam Prism separates books from papers, slides and paperwork. Exact and re-saved copies are set aside. Every skipped file is listed, and a book it got wrong can go back on the shelf.

**Fits the time you have.** Say "5 min, a story" or "how to deal with annoying people". Full-text search finds phrases deep inside a chapter, Prism chooses among up to 180 candidates, and Folio counts the words on consecutive pages from where you stopped. After a few pages it learns how fast you read each kind of book.

**Stays out of the way.** Original pages keep their diagrams and equations. Clean text has type size, spacing and three paper colours. There are highlights, margin notes, contents, search inside the book, a focus mode, and read-aloud that keeps your place. EPUBs open with their covers and chapters.

**Brings you back.** You stop at a page, not at a guilt trip. A question carried from last night comes before the next page. *Previously* only uses pages before the one you're on, so it can't give away what's next.

**Checks what stayed.** Close the book and say what you remember, by voice or by typing, in English or mixed with Hindi. Quotations are verified against the page before they are shown. For nonfiction, Folio can find the same idea in another of your books, or set a problem neither book mentions.

**Gives you something to keep.** A finished book becomes a typeset PDF or Markdown edition: your lines, your notes, your answers, with page numbers. Folio's words are always labelled as Folio's.

![The last page: the book closes, with what the reader kept](docs/finished.png)

## The design

Three things carry meaning. **Cloth** is which book: the app takes its colour from the cover you are reading. **Page edges** are how much: today's pages are lit in the side of the book. **Marigold** is your place.

## Sarvam in Folio

| Service | What it does here |
|---|---|
| Prism | Sorts the folder, chooses chapters, checks recall and practice answers, finds the related chapter in another book |
| Sarvam 105B | Translates each page knowing who is in the scene, writes recaps, reading questions, explanations, practice problems and missing chapter lists |
| Sarvam Translate / Mayura | Questions in the reader's language, and a fallback for any paragraph or note whose translation fails a check |
| Bulbul | Reads the book, recaps and translations aloud |
| Dictate, with Saaras v4 as backup | Spoken recall, including code-mixed speech |
| Document AI | Scanned covers, contents and pages |

Hindi, Bengali, Tamil, Telugu, Marathi, Gujarati, Kannada, Malayalam, Punjabi and Odia are supported. The Hindi for *The Last Ferry*, with its questions and recaps, was drafted and edited with AI. No native speaker has reviewed it yet. Everything else is translated live and can be wrong.

## Run it on your own library

Python 3.11+, and FFmpeg for recorded audio. The web interface has no build step.

```bash
git clone https://github.com/Arshgill01/folio.git
cd folio
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open [localhost](http://127.0.0.1:8000), choose the folder icon, and index Downloads and Documents or any folder. Your files are never moved or renamed. The index, covers, highlights and extracted text live in `~/.folio`, and what you recall is written as Markdown to `~/ReadingMemory`. Change these with `FOLIO_DATA_DIR` and `FOLIO_MEMORY_DIR`.

Sorting, planning, reading, highlights, search and typed notes work without a key. For the Sarvam features, set `SARVAM_API_KEY` in the environment. Sarvam then receives filenames, excerpts, page slices, spoken audio or notes, depending on the feature. Keep local folder mode bound to your own computer.

The **hosted demo** takes PDFs and DRM-free EPUBs up to 15 MB. A cookie separates visitors, and your shelf is kept for seven days after your last visit. Please use books you don't mind uploading.

## Test it

```bash
python -m pytest -q
# Browser checks need Playwright, Chrome and Node
python tests/check_reading.py
python tests/check_annotations.py
python tests/check_listen.py
python tests/check_pace.py
# Live checks need SARVAM_API_KEY and use credits
python tests/live_killtest_bilingual_margin.py
python tests/live_killtest_shelf_resonance.py
python tests/live_killtest_second_thought.py
```

The [evaluation notes](docs/evaluation.md) list the 66 public PDFs we sorted, the first blind results, and what is still wrong. We have not studied whether people read more with Folio, so we don't claim it.

*Meditations* is George Long's public-domain translation, complete. Every other sample book is a Folio original. To deploy, `pip install modal`, then `modal deploy modal_app.py`. It expects a Modal secret named `sarvam-api-key`.
