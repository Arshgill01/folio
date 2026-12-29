# What we measured

We gave Folio two separate folders of public PDFs. Each contained 18 books, 15 other documents and three extra copies. We identified the expected books, categories and relevant books for each request before running the reader on each folder. [Collection one](../tests/public_pdfs.json) and [collection two](../tests/public_pdfs_2.json) include source links, file digests, labels and queries.

The starting point was [82d7857](https://github.com/Arshgill01/folio/commit/82d78575233083840bb1d4513cea2982133002e4). Both collections were used during development. **The final results are regression checks.** The first pass on the second collection gives a better sense of how well the changes carried over to new files.

| Offline check | Starting point, both folders | First run on folder two after working on folder one | After tuning, both folders |
|---|---:|---:|---:|
| Book or non-book correct | 40/66 | 27/33 | 66/66 |
| Exact shelf correct, seven categories | 18/66 | 24/33 | 66/66 |
| Relevant book ranked first | 19/27 | 14/14 | 27/27 |
| Relevant book among first four | 22/27 | 14/14 | 27/27 |
| Exact copies grouped | 6/6 | 3/3 | 6/6 |

The six false positives on that first run were two policy reports, two hardware datasheets, a technical standard and a shareholder letter. We added structural cues for those formats and tests for books *about* those subjects. English-language official documents are better represented here than those in other languages.

## Live services

We ran the Sarvam Prism classification path on real probes from all 66 files. Book versus non-book was correct for **66/66**. The expected shelf matched **64/66**. The two disagreements were *Think DSP* (computing versus engineering) and *All Men Are Brothers* (narrative versus philosophy).

Separately, we sent the live ranker the fitted chapter candidates from the local index for each of the 27 requests. **26/27** returned a relevant book first and **27/27** returned one within four picks. The autobiography request brought up *All Men Are Brothers* before Gandhi’s autobiography. These runs isolate the two services and do not measure a single end-to-end hosted upload. Service responses can change between runs.

We count a hit when the result belongs to one of the preselected relevant books. That does not establish that each chosen page is ideal, that a reading-time estimate fits every person, or that people finish more books over time. We have no longitudinal reading study. Separate tests cover whole-page budgets, slower reading speeds, keeping a place after a restart, and limiting recall and quotations to the chosen pages.

## Repeat the offline checks

Use the source URLs in each manifest to obtain the same editions where permitted. Name them as listed in the manifest and keep the two collections separate. The benchmark checks SHA-256 before scanning temporary copies. The repository contains no copies of these public PDFs.

```bash
python tests/bench_public.py /path/to/collection-one
python tests/bench_public.py /path/to/collection-two --corpus 2
FOLIO_TEST_PDFS=/path/to/collection-one python -m pytest -q
```

The optional real-book tests cover the entire 479-page *Pride and Prejudice* PDF, including its final chapter, and a technical textbook. Without the local files the synthetic fixtures still run. The [browser check](../tests/check_reading.py) exercises the journey from picking a sitting to coming back to a bookmark and checking a note.
