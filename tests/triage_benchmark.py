"""Reproducible, diverse, non-tautological PDF triage benchmark.

Covers:
1. Book vs non-book classification (incl. hard negatives, hard positives, non-English, scans)
2. Metadata extraction (clean title + author from PDF metadata, cover/title pages, filenames)
3. Shelf bucketing (5 book shelves + 2 non-book shelves) & cognitive_load calibration
4. Duplicate & near-duplicate detection (exact, re-saved/re-compressed, mirror copy, canonical winner,
   plus hard non-duplicate pairs: Vol 1 vs Vol 2, A1 vs A2, distinct 0-text scans)

Run directly:
    python3 tests/triage_benchmark.py
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf as fitz
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import library as lib_mod


def _find_unicode_font() -> str | None:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in candidates:
        if Path(p).is_file():
            return p
    return None


UNICODE_FONT = _find_unicode_font()


def _register_font(page: fitz.Page, use_unicode: bool = False) -> str:
    if use_unicode and UNICODE_FONT:
        page.insert_font(fontname="uni", fontfile=UNICODE_FONT)
        return "uni"
    return "helv"


def _render_scan_page_image(seed: int, *, landscape: bool = False, receipt: bool = False) -> bytes:
    """Create a deterministic synthetic scanned page raster (0 embedded text)."""
    w, h = (960, 540) if landscape else (620, 880)
    bg = (244, 240, 232) if not landscape else (248, 249, 252)
    im = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(im)
    if receipt:
        draw.rectangle([40, 40, w - 40, 120], outline=(60, 60, 60), width=2)
        for row in range(10):
            y = 160 + row * 55
            draw.line([(50, y), (w - 50, y)], fill=(140, 140, 140), width=1)
            draw.rectangle([60, y + 12, 260, y + 26], fill=(90, 90, 90))
            draw.rectangle([w - 160, y + 12, w - 60, y + 26], fill=(70, 70, 70))
    else:
        # Simulate book prose lines with seed-dependent variation
        y = 95
        for idx in range(24):
            line_w = w - 140 - ((seed * 31 + idx * 17) % 110)
            draw.rectangle([70, y, 70 + max(120, line_w), y + 9], fill=(55, 52, 48))
            y += 28
            if y > h - 90:
                break
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=78)
    return buf.getvalue()


def _make_pdf(
    path: Path,
    *,
    pages_spec: list[dict[str, Any]],
    meta: dict[str, str] | None = None,
    toc: list[list[Any]] | None = None,
    page_size: tuple[float, float] = (595, 842),
    use_unicode: bool = False,
) -> Path:
    doc = fitz.open()
    w, h = page_size
    for spec in pages_spec:
        pw, ph = spec.get("size", (w, h))
        page = doc.new_page(width=pw, height=ph)
        if spec.get("scan_image") is not None:
            page.insert_image(page.rect, stream=spec["scan_image"])
            continue
        font = _register_font(page, use_unicode=use_unicode)
        if spec.get("blank"):
            continue
        if spec.get("cover"):
            cov = spec["cover"]
            if cov.get("kicker"):
                page.insert_textbox(
                    fitz.Rect(60, 70, pw - 60, 110),
                    cov["kicker"],
                    fontsize=cov.get("kicker_size", 11),
                    fontname=font,
                )
            if cov.get("title"):
                page.insert_textbox(
                    fitz.Rect(60, 150, pw - 60, 380),
                    cov["title"],
                    fontsize=cov.get("title_size", 34),
                    fontname=font,
                )
            if cov.get("subtitle"):
                page.insert_textbox(
                    fitz.Rect(60, 390, pw - 60, 480),
                    cov["subtitle"],
                    fontsize=cov.get("subtitle_size", 15),
                    fontname=font,
                )
            if cov.get("author"):
                page.insert_textbox(
                    fitz.Rect(60, ph - 140, pw - 60, ph - 70),
                    cov["author"],
                    fontsize=cov.get("author_size", 14),
                    fontname=font,
                )
            continue

        if spec.get("two_col"):
            y0 = 56.0
            if spec.get("header"):
                page.insert_textbox(fitz.Rect(45, 24, pw - 45, 50), spec["header"], fontsize=9, fontname=font)
            if spec.get("title"):
                page.insert_textbox(fitz.Rect(45, y0, pw - 45, y0 + 70), spec["title"], fontsize=16, fontname=font)
                y0 += 72
            if spec.get("authors"):
                page.insert_textbox(fitz.Rect(45, y0, pw - 45, y0 + 38), spec["authors"], fontsize=10, fontname=font)
                y0 += 42
            left_text, right_text = spec["two_col"]
            mid = pw / 2.0
            page.insert_textbox(fitz.Rect(42, y0, mid - 12, ph - 48), left_text, fontsize=9.5, fontname=font, lineheight=1.3)
            page.insert_textbox(fitz.Rect(mid + 12, y0, pw - 42, ph - 48), right_text, fontsize=9.5, fontname=font, lineheight=1.3)
            continue

        if spec.get("slide"):
            sl = spec["slide"]
            page.insert_textbox(
                fitz.Rect(50, 40, pw - 50, 120),
                sl.get("title", ""),
                fontsize=sl.get("title_size", 28),
                fontname=font,
            )
            body = "\n".join(sl.get("bullets", []))
            page.insert_textbox(
                fitz.Rect(60, 140, pw - 60, ph - 70),
                body,
                fontsize=sl.get("body_size", 19),
                fontname=font,
                lineheight=1.5,
            )
            if sl.get("footer"):
                page.insert_textbox(fitz.Rect(50, ph - 45, pw - 50, ph - 15), sl["footer"], fontsize=10, fontname=font)
            continue

        # Standard single-column page
        y = 58.0
        if spec.get("running_header"):
            page.insert_textbox(fitz.Rect(60, 26, pw - 60, 46), spec["running_header"], fontsize=8.5, fontname=font)
        if spec.get("heading"):
            page.insert_textbox(
                fitz.Rect(60, y, pw - 60, y + 54),
                spec["heading"],
                fontsize=spec.get("heading_size", 18),
                fontname=font,
            )
            y += 58
        body = spec.get("body", "")
        if body:
            page.insert_textbox(
                fitz.Rect(60, y, pw - 60, ph - 55),
                body,
                fontsize=spec.get("body_size", 11.5),
                fontname=font,
                lineheight=1.45,
            )
        if spec.get("page_num"):
            page.insert_textbox(fitz.Rect(pw - 90, ph - 40, pw - 55, ph - 20), str(spec["page_num"]), fontsize=9, fontname=font)

    if meta:
        doc.set_metadata(meta)
    if toc:
        doc.set_toc(toc)
    doc.save(path, deflate=True, garbage=3)
    doc.close()
    return path


def _repeat_paragraphs(paras: list[str], count: int) -> str:
    out = []
    for i in range(count):
        out.append(paras[i % len(paras)])
    return "\n\n".join(out)


@dataclass
class CaseLabel:
    filename: str
    is_book: bool
    shelf: str  # cs_ml, math_eng, languages, fiction_narrative, philosophy_mind, academic_paper, nonbook_noise
    category: str  # e.g. hard_negative_paper, hard_positive_book_about_papers, non_english_book, etc.
    expected_title_substrings: list[str] = field(default_factory=list)
    expected_author_substring: str | None = None
    expected_needs_ocr: bool = False
    load_range: tuple[float, float] = (1.0, 5.0)
    duplicate_group: str | None = None
    canonical_in_group: bool = False


def build_benchmark_corpus(out_dir: Path) -> list[CaseLabel]:
    """Generate a rich, reproducible 46-PDF benchmark corpus with ground-truth labels."""
    out_dir.mkdir(parents=True, exist_ok=True)
    labels: list[CaseLabel] = []

    # =========================================================================
    # A. HARD POSITIVES (Books that fool naive keyword / layout rules)
    # =========================================================================

    # 1. Book ABOUT writing scientific papers (contains 'abstract', 'references', 'arXiv', 'journal'!)
    p1 = out_dir / "craft_of_research_writing.pdf"
    writing_paras = [
        "Many young researchers treat the abstract as an afterthought written ten minutes before submission. Yet a strong manuscript begins long before the first draft, when the writer decides which single claim deserves the reader's time and which auxiliary experiments belong in an appendix rather than the main arc.",
        "When you read an arXiv preprint or a journal article closely, notice how the opening paragraph narrows from a broad puzzle to a concrete gap. Clear prose respects the reader's working memory: each sentence connects old information on the left to new information on the right.",
        "Even your references section tells a story about intellectual honesty. Rather than stuffing forty tangential citations into the introduction, cite the few foundational works whose methods genuinely shaped your experimental setup and explain why your framing diverges.",
    ]
    pages_1 = [
        {"cover": {"kicker": "WRITING & RESEARCH CRAFT", "title": "How to Write Clear Scientific Papers", "subtitle": "A Practical Book on Argument, Revision, and Clarity", "author": "By Elena Rostova"}},
        {"heading": "Copyright", "body": "Copyright 2024 Elena Rostova.\nAll rights reserved. First Edition.\nPublished by Northbridge University Press.\nISBN 978-0-521-88912-4\nLibrary of Congress Cataloging-in-Publication Data."},
        {"heading": "Contents", "body": "Chapter 1: Choosing a Worthy Question .... 4\nChapter 2: Drafting the Opening and Abstract .... 8\nChapter 3: Tables, Figures, and References .... 12\nChapter 4: Revision Without Perfectionism .... 16"},
    ]
    for i in range(4, 21):
        ch_idx = (i - 4) // 4 + 1
        ch_names = ["Chapter 1: Choosing a Worthy Question", "Chapter 2: Drafting the Opening and Abstract", "Chapter 3: Tables, Figures, and References", "Chapter 4: Revision Without Perfectionism"]
        pages_1.append({
            "running_header": "HOW TO WRITE CLEAR SCIENTIFIC PAPERS",
            "heading": ch_names[min(3, ch_idx - 1)] if (i - 4) % 4 == 0 else "",
            "body": _repeat_paragraphs(writing_paras, 4),
            "page_num": i,
        })
    _make_pdf(
        p1,
        pages_spec=pages_1,
        meta={"title": "How to Write Clear Scientific Papers", "author": "Elena Rostova", "creator": "InDesign"},
        toc=[[1, "Chapter 1: Choosing a Worthy Question", 4], [1, "Chapter 2: Drafting the Opening and Abstract", 8], [1, "Chapter 3: Tables, Figures, and References", 12], [1, "Chapter 4: Revision Without Perfectionism", 16]],
    )
    labels.append(CaseLabel(
        filename=p1.name, is_book=True, shelf="philosophy_mind", category="hard_positive_book_about_papers",
        expected_title_substrings=["How to Write Clear Scientific Papers"], expected_author_substring="Elena Rostova",
        load_range=(1.4, 3.0),
    ))

    # 2. Book ABOUT presentations and slides (mentions 'slides', 'bullet points', 'keynote' in prose!)
    p2 = out_dir / "visual_storytelling.pdf"
    talk_paras = [
        "Most terrible talks fail before the speaker ever opens slide software. People treat their slide deck as a teleprompter, crowding eighty words onto a single projection while the audience tries to read and listen at once and succeeds at neither.",
        "Great visual storytelling separates the spoken narrative from the visual anchor. Whether you use Keynote or a whiteboard, a calm room notices rhythm, pauses, contrast, and deliberate restraint far more than decorative transitions or bulleted checklists.",
        "Practice the opening ninety seconds aloud until you can look straight at the people in the back row. When the idea itself carries momentum, every visual element serves clarity rather than hiding uncertainty behind jargon.",
    ]
    pages_2 = [
        {"cover": {"title": "Designing Persuasive Talks", "subtitle": "Clarity, Pacing, and Visual Restraint on Stage", "author": "Marcus Lindholm"}},
        {"heading": "Copyright", "body": "Published by Harbor Press. ISBN 978-1-942188-40-2. All rights reserved. Printed in the United Kingdom."},
        {"heading": "Table of Contents", "body": "Chapter 1: Beyond Bullet Slides .... 4\nChapter 2: Narrative Arc and Tension .... 9\nChapter 3: Rehearsing for Presence .... 14"},
    ]
    for i in range(4, 19):
        pages_2.append({
            "running_header": "DESIGNING PERSUASIVE TALKS",
            "heading": f"Chapter {(i-4)//5 + 1}: Visual Restraint" if (i - 4) % 5 == 0 else "",
            "body": _repeat_paragraphs(talk_paras, 4),
            "page_num": i,
        })
    _make_pdf(p2, pages_spec=pages_2, meta={"title": "", "author": "", "creator": "Calibre 7.1"})
    labels.append(CaseLabel(
        filename=p2.name, is_book=True, shelf="philosophy_mind", category="hard_positive_book_about_slides",
        expected_title_substrings=["Designing Persuasive Talks"], expected_author_substring="Marcus Lindholm",
        load_range=(1.1, 2.6),
    ))

    # 3. Dense Math/Physics Textbook via pdfTeX with junk meta title and Bibliography at end
    p3 = out_dir / "9780521880688.pdf"
    math_paras = [
        "Theorem 3.4 (Spectral Decomposition). Let T be a compact self-adjoint linear operator on a separable Hilbert space H over C. Then there exists an orthonormal basis of eigenvectors {e_k} with real eigenvalues lambda_k converging to zero, such that Tx = sum_k lambda_k <x, e_k> e_k for every x in H.",
        "Proof. Consider the Rayleigh quotient R(x) = <Tx, x> / ||x||^2 on the unit sphere. By compactness of T and weak sequential compactness of the closed unit ball, |R(x)| attains its supremum ||T|| at some unit vector e_1. Orthogonality of invariant subspaces yields the inductive step by restricting T to span(e_1)^perp. Q.E.D.",
        "Exercise 3.12. Compute the resolvent spectrum of the Volterra integral operator (Vf)(t) = integral_0^t f(s) ds on L^2[0,1] and prove that it has no nonzero eigenvalues despite positive operator norm. Hint: apply the Cauchy-Schwarz inequality iteratively to ||V^n||.",
    ]
    pages_3 = [
        {"cover": {"title": "Functional Analysis and Operator Theory", "subtitle": "A Graduate Textbook with Exercises", "author": "Dr. Henrik Lindqvist"}},
        {"heading": "Copyright", "body": "Cambridge Mathematical Series. ISBN 978-0-521-88068-8. Second Edition. All rights reserved."},
        {"heading": "Contents", "body": "Chapter 1: Banach Spaces .... 4\nChapter 2: Hilbert Geometry .... 11\nChapter 3: Spectral Theory .... 18\nChapter 4: Unbounded Operators .... 25\nBibliography .... 31"},
    ]
    for i in range(4, 31):
        pages_3.append({
            "running_header": "FUNCTIONAL ANALYSIS AND OPERATOR THEORY",
            "heading": f"Chapter {(i-4)//7 + 1}: Operator Spaces" if (i - 4) % 7 == 0 else "",
            "body": _repeat_paragraphs(math_paras, 4),
            "page_num": i,
        })
    pages_3.append({"heading": "Bibliography", "body": "[1] Rudin, W. Functional Analysis. McGraw-Hill, 1991.\n[2] Lax, P. Functional Analysis. Wiley, 2002.\n[3] Reed, M. and Simon, B. Methods of Modern Mathematical Physics, Vol. 1. Academic Press, 1980."})
    _make_pdf(
        p3,
        pages_spec=pages_3,
        meta={"title": "main.tex", "author": "LaTeX user", "producer": "pdfTeX-1.40.25", "creator": "LaTeX with hyperref"},
        toc=[[1, "Chapter 1: Banach Spaces", 4], [1, "Chapter 2: Hilbert Geometry", 11], [1, "Chapter 3: Spectral Theory", 18], [1, "Chapter 4: Unbounded Operators", 25], [1, "Bibliography", 31]],
    )
    labels.append(CaseLabel(
        filename=p3.name, is_book=True, shelf="math_eng", category="hard_positive_latex_math_textbook",
        expected_title_substrings=["Functional Analysis"], expected_author_substring="Henrik Lindqvist",
        load_range=(3.2, 5.0),
    ))

    # 4. CS Systems Textbook: Anna's Archive hash filename, image cover p.1, blank p.2, title page p.3!
    p4 = out_dir / "Designing_Data_Systems -- 7a9f3c1e8b2d4f0a6c5e1b9d -- Anna's Archive.pdf"
    sys_paras = [
        "Distributed consensus protocols must tolerate asynchronous network delays, packet loss, and crash-recovery restarts without sacrificing linearizability. In Raft and Paxos, quorum intersection guarantees that every committed log entry survives leader transitions even during network partitions.",
        "Storage engines trade write amplification against read latency. Log-structured merge-trees (LSM-trees) buffer mutations in an in-memory memtable and flush sorted string tables sequentially to NVMe, relying on Bloom filters and leveled compaction to keep point lookups fast.",
        "Backpressure and bounded queues prevent cascading failures across microservice topologies. When downstream latency spikes, shedding load early with adaptive concurrency limits preserves p99 latency for admitted requests rather than exhausting thread pools.",
    ]
    pages_4 = [
        {"scan_image": _render_scan_page_image(401)},  # Image-only cover on page 1!
        {"blank": True},
        {"cover": {"title": "Reliable Storage and Consensus Systems", "subtitle": "Internals of Databases, Logs, and Replication", "author": "By Ananya Deshmukh"}},
        {"heading": "Copyright", "body": "ISBN 978-1-4920-9102-8. First Edition. Published by Meridian Technical Press."},
    ]
    for i in range(5, 25):
        pages_4.append({
            "running_header": "RELIABLE STORAGE AND CONSENSUS SYSTEMS",
            "heading": f"Chapter {(i-5)//5 + 1}: Replication and Storage" if (i - 5) % 5 == 0 else "",
            "body": _repeat_paragraphs(sys_paras, 4),
            "page_num": i,
        })
    _make_pdf(
        p4,
        pages_spec=pages_4,
        meta={"title": "Untitled", "author": "Admin", "producer": "Acrobat Distiller"},
        toc=[[1, "Chapter 1: Storage Engines", 5], [1, "Chapter 2: Replication", 10], [1, "Chapter 3: Consensus", 15], [1, "Chapter 4: Backpressure", 20]],
    )
    labels.append(CaseLabel(
        filename=p4.name, is_book=True, shelf="cs_ml", category="hard_positive_image_cover_title_p3",
        expected_title_substrings=["Reliable Storage and Consensus Systems"], expected_author_substring="Ananya Deshmukh",
        load_range=(2.3, 4.2),
    ))

    # 5. Fiction novella with cryptic filename, junk Word metadata, ALL-CAPS cover
    p5 = out_dir / "download (7).pdf"
    fic_paras = [
        "The ferry docked twenty minutes past dusk, its horn rolling across the wet slate roofs of the harbor town. Mara lifted her canvas satchel from the bench and stepped onto the timber pier, where salt mist already clung to the iron streetlamps.",
        "Her grandfather had left only a brass compass, two notebooks bound in faded linen, and a letter postmarked from Lisbon in the winter of 1983. Nobody on the island spoke willingly about the lighthouse fire, though everyone remembered the night the bells rang out of season.",
        "She walked uphill past the shuttered bakery and turned into the narrow lane behind the stone wall. Inside the courtyard, an old fig tree leaned over the well, and a single yellow lamp burned behind the kitchen curtains.",
    ]
    pages_5 = [
        {"cover": {"title": "THE GLASS HARBOR", "subtitle": "A NOVELLA", "author": "BY CLARA MENDEL"}},
        {"heading": "Copyright", "body": "Copyright 2023 Clara Mendel. A work of fiction. First paperback edition. ISBN 978-0-385-54901-1."},
    ]
    for i in range(3, 17):
        pages_5.append({
            "heading": f"Chapter {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "",
            "body": _repeat_paragraphs(fic_paras, 4),
            "page_num": i,
        })
    _make_pdf(p5, pages_spec=pages_5, meta={"title": "Microsoft Word - draft_final.docx", "author": "macbook"})
    labels.append(CaseLabel(
        filename=p5.name, is_book=True, shelf="fiction_narrative", category="hard_positive_cryptic_filename_fiction",
        expected_title_substrings=["The Glass Harbor"], expected_author_substring="Clara Mendel",
        load_range=(1.0, 2.2),
    ))

    # 6. Illustrated front-matter book (pp.1-10 image plates, pp.11-24 dense prose) -> MUST NOT be needs_ocr!
    p6 = out_dir / "atlas_of_wandering.pdf"
    travel_paras = [
        "We crossed the mountain pass before sunrise while frost still crusted the gravel shoulders. Down in the valley, woodsmoke curled above stone chimneys and shepherds guided their flocks across the wooden footbridge toward the southern meadow.",
        "Every village along the river kept its own calendar of winds and harvests. Over tea in the courtyard, the ferryman sketched the old caravan route across the back of a folded timetable and named three bridges washed away in the floods of ninety-four.",
        "Travel slows down once you stop treating towns as checkpoints. Sitting for an entire afternoon on the steps of a market square teaches more about a province than rushing through six monuments with a guidebook open.",
    ]
    pages_6 = [{"scan_image": _render_scan_page_image(600 + k)} for k in range(10)]
    pages_6.append({"cover": {"title": "Footpaths Along the River", "subtitle": "A Memoir of Slow Journeys", "author": "Nikhil Varma"}})
    for i in range(12, 25):
        pages_6.append({
            "heading": f"Chapter {(i-12)//4 + 1}: The Valley Road" if (i - 12) % 4 == 0 else "",
            "body": _repeat_paragraphs(travel_paras, 4),
            "page_num": i,
        })
    _make_pdf(p6, pages_spec=pages_6, meta={"title": "Footpaths Along the River", "author": "Nikhil Varma"})
    labels.append(CaseLabel(
        filename=p6.name, is_book=True, shelf="fiction_narrative", category="hard_positive_illustrated_front_matter",
        expected_title_substrings=["Footpaths Along the River"], expected_author_substring="Nikhil Varma",
        expected_needs_ocr=False, load_range=(1.0, 2.3),
    ))

    # 7. Quantitative Engineering textbook (Vol 1) + Vol 2 (distinct-volume non-duplicate test!)
    eng_v1_paras = [
        "Linear time-invariant control systems are analyzed in the complex frequency domain via the Laplace transform. Pole locations in the left half-plane determine asymptotic stability, damping ratio zeta, and natural frequency omega_n of the closed-loop transient response.",
        "Bode magnitude and phase plots provide gain margin and phase margin directly from open-loop frequency response G(j*omega). Lead-lag compensators reshape the crossover region to meet steady-state tracking error and disturbance rejection specifications.",
        "Nyquist stability criterion relates encirclements of the critical point (-1, 0) to right-half-plane closed-loop poles. State-space realization expresses input-output dynamics as dx/dt = Ax + Bu, y = Cx + Du with controllability and observability Gramians.",
    ]
    eng_v2_paras = [
        "Nonlinear feedback systems exhibit limit cycles, bifurcations, and region-of-attraction boundaries that linearization cannot capture. Lyapunov direct method proves global asymptotic stability by constructing a positive definite energy function V(x) with negative definite derivative along trajectories.",
        "Kalman filtering computes the minimum mean-square error state estimate under Gaussian process and measurement noise by alternating Riccati covariance propagation with innovation updates. Extended and unscented filters adapt this recursion to curved manifolds.",
        "Model predictive control solves a finite-horizon constrained quadratic program at every sampling instant, applying only the first control action in receding-horizon fashion while enforcing actuator saturation and state safety invariants.",
    ]
    for vol_num, fname, subtitle, paras in [
        (1, "linear_control_systems_vol1.pdf", "Volume 1: Frequency Domain and Classical Feedback", eng_v1_paras),
        (2, "linear_control_systems_vol2.pdf", "Volume 2: Nonlinear Lyapunov and Optimal Control", eng_v2_paras),
    ]:
        pv = out_dir / fname
        p_spec = [
            {"cover": {"title": f"Modern Control Engineering Vol. {vol_num}", "subtitle": subtitle, "author": "Prof. K. Subramanian"}},
            {"heading": "Copyright", "body": f"ISBN 978-0-13-44820{vol_num}-5. Engineering Reference Series. All rights reserved."},
        ]
        for i in range(3, 19):
            p_spec.append({
                "heading": f"Chapter {(i-3)//4 + 1}: System Dynamics" if (i - 3) % 4 == 0 else "",
                "body": _repeat_paragraphs(paras, 4),
                "page_num": i,
            })
        _make_pdf(pv, pages_spec=p_spec, meta={"title": f"Modern Control Engineering Vol. {vol_num}", "author": "K. Subramanian"})
        labels.append(CaseLabel(
            filename=pv.name, is_book=True, shelf="math_eng", category="hard_positive_distinct_volume",
            expected_title_substrings=[f"Modern Control Engineering Vol. {vol_num}"], expected_author_substring="Subramanian",
            load_range=(2.8, 4.8),
        ))

    # 8. Practical CS Book + Exact Duplicate with newer mtime on "(1)" copy!
    p8 = out_dir / "rust_concurrency_guide.pdf"
    rust_paras = [
        "Rust enforces thread safety at compile time through the Send and Sync marker traits. Ownership rules prevent data races before the binary ever runs, forcing shared mutable state through explicit synchronization primitives such as Mutex, RwLock, or atomic memory orderings.",
        "Asynchronous runtimes like Tokio multiplex thousands of lightweight futures onto a work-stealing thread pool. Avoiding blocking system calls inside async tasks is crucial so executor worker threads never stall pending socket polls.",
        "Bounded channels decouple producer and consumer stages while exposing backpressure when queues fill. Measuring tail latency with histograms reveals lock contention far earlier than throughput averages alone.",
    ]
    pages_8 = [
        {"cover": {"title": "Practical Concurrency in Rust", "subtitle": "Ownership, Atomics, and Async Systems", "author": "Devon Park"}},
        {"heading": "Copyright", "body": "ISBN 978-1-7185-0310-6. First Edition. Published by Ironwood Press."},
    ]
    for i in range(3, 17):
        pages_8.append({
            "heading": f"Chapter {(i-3)//4 + 1}: Safe Concurrency" if (i - 3) % 4 == 0 else "",
            "body": _repeat_paragraphs(rust_paras, 4),
            "page_num": i,
        })
    _make_pdf(
        p8, pages_spec=pages_8,
        meta={"title": "Practical Concurrency in Rust", "author": "Devon Park"},
        toc=[[1, "Chapter 1: Ownership and Threads", 3], [1, "Chapter 2: Atomics and Locks", 7], [1, "Chapter 3: Async Runtimes", 11]],
    )
    p8_dup = out_dir / "rust_concurrency_guide (1).pdf"
    shutil.copyfile(p8, p8_dup)
    # Give ugly copy a NEWER mtime to expose canonical-selection bugs!
    now = time.time()
    os.utime(p8, (now - 3600, now - 3600))
    os.utime(p8_dup, (now, now))
    labels.append(CaseLabel(
        filename=p8.name, is_book=True, shelf="cs_ml", category="book_exact_dup_canonical",
        expected_title_substrings=["Practical Concurrency in Rust"], expected_author_substring="Devon Park",
        load_range=(2.0, 3.8), duplicate_group="rust_exact", canonical_in_group=True,
    ))
    labels.append(CaseLabel(
        filename=p8_dup.name, is_book=True, shelf="cs_ml", category="book_exact_dup_copy",
        expected_title_substrings=["Practical Concurrency in Rust"], expected_author_substring="Devon Park",
        load_range=(2.0, 3.8), duplicate_group="rust_exact", canonical_in_group=False,
    ))

    # 9. Philosophy/Mind book + Re-saved / Re-compressed Near-Duplicate (different bytes + extra blank cover!)
    p9 = out_dir / "quiet_attention.pdf"
    mind_paras = [
        "Attention is not a passive spotlight that simply illuminates whatever arrives loudest. It is an ethical faculty: what you repeatedly notice shapes what you consider urgent, what you fear, and what you quietly neglect over decades.",
        "Stoic reflection begins with a distinction between events outside your command and the judgments you attach to them. Pausing between stimulus and interpretation dissolves half of modern anxiety before it hardens into resentment.",
        "Deep craft requires protecting unfragmented mornings from reactive communication. One honest hour of solitary thinking accomplishes more durable progress than an entire afternoon spent answering shallow notifications.",
    ]
    pages_9 = [
        {"cover": {"title": "The Discipline of Quiet Attention", "subtitle": "Essays on Judgment, Focus, and Restraint", "author": "Sora Takahashi"}},
        {"heading": "Copyright", "body": "ISBN 978-0-593-42100-9. First Edition. Published by Stillwater Books."},
    ]
    for i in range(3, 15):
        pages_9.append({
            "heading": f"Chapter {(i-3)//3 + 1}: Deliberate Focus" if (i - 3) % 3 == 0 else "",
            "body": _repeat_paragraphs(mind_paras, 4),
            "page_num": i,
        })
    _make_pdf(
        p9, pages_spec=pages_9,
        meta={"title": "The Discipline of Quiet Attention", "author": "Sora Takahashi"},
        toc=[[1, "Chapter 1: Deliberate Focus", 3], [1, "Chapter 2: Stoic Pause", 6], [1, "Chapter 3: Solitary Craft", 9]],
    )
    # Near-duplicate: different bytes, extra promo/blank page at front, no TOC, different metadata!
    p9_dup = out_dir / "Quiet_Attention_compressed_copy.pdf"
    pages_9_dup = [{"heading": "Downloaded from Mirror", "body": "Shared for personal study."}] + pages_9
    _make_pdf(p9_dup, pages_spec=pages_9_dup, meta={"title": "Untitled", "author": "", "producer": "Ghostscript 10.0"})
    os.utime(p9, (now - 7200, now - 7200))
    os.utime(p9_dup, (now - 10, now - 10))
    labels.append(CaseLabel(
        filename=p9.name, is_book=True, shelf="philosophy_mind", category="book_neardup_canonical",
        expected_title_substrings=["Quiet Attention"], expected_author_substring="Sora Takahashi",
        load_range=(1.2, 2.8), duplicate_group="quiet_near", canonical_in_group=True,
    ))
    labels.append(CaseLabel(
        filename=p9_dup.name, is_book=True, shelf="philosophy_mind", category="book_neardup_copy",
        expected_title_substrings=["Quiet Attention"], expected_author_substring="Sora Takahashi",
        load_range=(1.2, 2.8), duplicate_group="quiet_near", canonical_in_group=False,
    ))

    # =========================================================================
    # B. NON-ENGLISH BOOKS (Hindi, German, French, Spanish, Japanese)
    # =========================================================================

    # 10. Hindi Novel (Native Fiction, Devanagari) -> MUST be fiction_narrative, NOT languages or noise!
    p10 = out_dir / "godan_edition.pdf"
    hindi_novel_paras = [
        "होरीराम ने दोनों बैलों को सानी-पानी दे कर अपनी स्त्री धनिया से कहा, गोबर को ऊख गोड़ने भेज देना। मैं न जाने कब लौटूँ। जरा मेरी लाठी दे दे। धनिया के दोनों हाथ गोबर से भरे थे। उपले पाथ कर आयी थी। बोली, अरे, कुछ रस-पानी तो कर लो। ऐसी जल्दी क्या है।",
        "गाँव की पगडंडी पर सुबह की धूप फैल रही थी और दूर खेतों में हल चलने की आवाज सुनाई देती थी। किसान के मन में एक ही लालसा थी कि द्वार पर एक गाय बँधी हो, पर महाजन का कर्ज और लगान की चिंता हर मौसम में उसका पीछा करती रही।",
        "शाम ढलते ही चौपाल पर गाँव के लोग इकट्ठे हुए और फसल, बारिश तथा शहर जाने वाले युवकों की कहानियाँ सुनाने लगे। जीवन की कठिनाइयों के बीच भी आँगन में हँसी और सहानुभूति का दीपक बुझने नहीं पाया।",
    ]
    pages_10 = [
        {"cover": {"title": "गोदान", "subtitle": "एक क्लासिक हिंदी उपन्यास", "author": "प्रेमचंद"}},
        {"heading": "प्रकाशन विवरण", "body": "प्रकाशक: सरस्वती साहित्य प्रकाशन, नई दिल्ली। प्रथम संस्करण। ISBN 978-81-267-1122-3। सर्वाधिकार सुरक्षित।"},
    ]
    for i in range(3, 15):
        pages_10.append({
            "heading": f"अध्याय {(i-3)//3 + 1}: गाँव की सुबह" if (i - 3) % 3 == 0 else "",
            "body": _repeat_paragraphs(hindi_novel_paras, 3),
            "page_num": i,
        })
    _make_pdf(p10, pages_spec=pages_10, meta={"title": "", "author": ""}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p10.name, is_book=True, shelf="fiction_narrative", category="non_english_hindi_novel",
        expected_title_substrings=["गोदान"], expected_author_substring="प्रेमचंद",
        load_range=(1.0, 2.5),
    ))

    # 11. Hindi Philosophy / Mind book (Devanagari)
    p11 = out_dir / "chintan_darshan.pdf"
    hindi_mind_paras = [
        "एकाग्रता कोई बाहरी दबाव नहीं है, बल्कि मन की शांत स्पष्टता है। जब विचार बार-बार अतीत के पछतावे और भविष्य की चिंता के बीच भटकते हैं, तब वर्तमान क्षण का अनुभव धुँधला पड़ जाता है।",
        "दर्शन का उद्देश्य केवल कठिन सिद्धांतों को याद करना नहीं, बल्कि प्रतिदिन के निर्णयों में विवेक और संयम का अभ्यास करना है। मौन और आत्मचिंतन से मनुष्य अपनी आदतों के मूल कारण को समझ सकता है।",
        "सच्चा अभ्यास धीरे-धीरे धैर्य के साथ बनता है। छोटे-छोटे कार्यों में पूर्ण ध्यान लगाना ही मानसिक अनुशासन की सबसे मजबूत नींव है।",
    ]
    pages_11 = [
        {"cover": {"title": "मन और एकाग्रता का दर्शन", "subtitle": "विवेक, ध्यान और आत्मचिंतन पर निबंध", "author": "आचार्य राघवेंद्र मिश्र"}},
        {"heading": "विषय-सूची", "body": "अध्याय 1: मन का स्वभाव .... 3\nअध्याय 2: मौन और विवेक .... 7\nअध्याय 3: दैनिक अभ्यास .... 11"},
    ]
    for i in range(3, 15):
        pages_11.append({
            "heading": f"अध्याय {(i-3)//4 + 1}: आत्मचिंतन" if (i - 3) % 4 == 0 else "",
            "body": _repeat_paragraphs(hindi_mind_paras, 3),
            "page_num": i,
        })
    _make_pdf(p11, pages_spec=pages_11, meta={"title": "मन और एकाग्रता का दर्शन", "author": "आचार्य राघवेंद्र मिश्र"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p11.name, is_book=True, shelf="philosophy_mind", category="non_english_hindi_philosophy",
        expected_title_substrings=["मन और एकाग्रता"], expected_author_substring="राघवेंद्र",
        load_range=(1.2, 2.8),
    ))

    # 12. Hindi Language Learning Workbook (Bilingual A1 -> languages!)
    p12 = out_dir / "hindi_workbook_a1.pdf"
    hindi_lang_paras = [
        "Lesson 1: Devanagari Vowels and Basic Greetings (नमस्ते / Namaste). In Hindi grammar, verbs agree with the gender and number of the subject. Practice reading each syllable aloud and complete the vocabulary flashcards below.",
        "Vocabulary List (शब्दावली): किताब (kitaab - book), पानी (paani - water), घर (ghar - house), समय (samay - time). Grammar Note: Postpositions like में (in) and पर (on) follow the noun in oblique case.",
        "Exercise 1.3: Translate the following beginner A1 sentences from English to Hindi and check the answer key at the back of the workbook.",
    ]
    pages_12 = [
        {"cover": {"title": "Complete Hindi Grammar Workbook A1", "subtitle": "Devanagari Script, Vocabulary, and Graded Exercises", "author": "Meera Kulkarni"}},
        {"heading": "Contents", "body": "Lesson 1: Script and Greetings .... 3\nLesson 2: Nouns and Postpositions .... 7\nLesson 3: Present Tense Verbs .... 11"},
    ]
    for i in range(3, 15):
        pages_12.append({
            "heading": f"Lesson {(i-3)//4 + 1}: Grammar and Vocabulary" if (i - 3) % 4 == 0 else "",
            "body": _repeat_paragraphs(hindi_lang_paras, 3),
            "page_num": i,
        })
    _make_pdf(p12, pages_spec=pages_12, meta={"title": "Complete Hindi Grammar Workbook A1", "author": "Meera Kulkarni"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p12.name, is_book=True, shelf="languages", category="non_english_hindi_language_workbook",
        expected_title_substrings=["Complete Hindi Grammar Workbook"], expected_author_substring="Meera Kulkarni",
        load_range=(1.0, 2.5),
    ))

    # 13 & 14. German Graded Readers A1 & A2 (distinct levels -> MUST NOT be duplicates!)
    de_a1_paras = [
        "Lektion 1: Im Café. Anna geht am Morgen in ein kleines Café in Berlin. Sie bestellt einen Kaffee und ein Brötchen. Der Kellner ist freundlich und fragt: Möchten Sie noch etwas? Nein, danke, sagt Anna.",
        "Wortschatz und Grammatik (A1): der Kaffee, das Brötchen, bestellen, trinken. Konjugation im Präsens: ich trinke, du trinkst, er trinkt. Übung 1: Ergänzen Sie die richtige Verbform in den folgenden Sätzen.",
        "Lektion 2: Am Bahnhof. Paul sucht das Gleis vier. Der Zug nach Hamburg fährt um neun Uhr ab. Er kauft eine Fahrkarte am Automaten und liest die Abfahrtstafel.",
    ]
    de_a2_paras = [
        "Kapitel 1: Der Umzug nach München. Seit drei Monaten arbeitet Lukas als Architekt in einer neuen Firma. Am Wochenende hilft ihm seine Schwester beim Auspacken der Bücherkisten, obwohl es draußen ununterbrochen regnet.",
        "Wortschatz und Übungen (A2): der Umzug, auspacken, obwohl, trotzdem. Nebensätze mit weil und obwohl: Das Verb steht am Ende des Nebensatzes. Aufgabe 2: Verbinden Sie die beiden Hauptsätze sinnvoll.",
        "Kapitel 2: Ein Abend im Theater. Nach der langen Woche besuchen sie eine Aufführung im alten Schauspielhaus und diskutieren anschließend in der Straßenbahn über das unerwartete Ende des Stücks.",
    ]
    for lvl, fname, title, paras in [
        ("A1", "german_reader_a1.pdf", "Deutsch Lernen: Kurze Geschichten A1", de_a1_paras),
        ("A2", "german_reader_a2.pdf", "Deutsch Lernen: Kurze Geschichten A2", de_a2_paras),
    ]:
        pg = out_dir / fname
        p_spec = [
            {"cover": {"title": title, "subtitle": f"Vokabeln, Grammatik und Übungen Niveau {lvl}", "author": "Katrin Weber"}},
            {"heading": "Inhaltsverzeichnis", "body": f"Kapitel 1 ({lvl}) .... 3\nKapitel 2 ({lvl}) .... 7\nWortschatz und Lösungen .... 11"},
        ]
        for i in range(3, 15):
            p_spec.append({"heading": f"Kapitel {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(paras, 3), "page_num": i})
        _make_pdf(pg, pages_spec=p_spec, meta={"title": title, "author": "Katrin Weber"}, use_unicode=True)
        labels.append(CaseLabel(
            filename=pg.name, is_book=True, shelf="languages", category="non_english_german_reader_distinct_level",
            expected_title_substrings=[f"Geschichten {lvl}"], expected_author_substring="Katrin Weber",
            load_range=(1.0, 2.2),
        ))

    # 15. German Native Novel + Mirror Near-Duplicate (z-lib.org)
    p15 = out_dir / "der_stille_garten.pdf"
    de_novel_paras = [
        "Der Novembernebel hing schwer über den alten Kastanien am Flussufer, als Johanna das eiserne Tor zum Garten öffnete. Seit dem Tod ihres Onkels hatte niemand mehr das Gewächshaus betreten, und zwischen den Steinplatten wuchs bereits dichtes Moos.",
        "In der oberen Schublade des Schreibtisches fand sie ein Bündel Briefe aus Wien, datiert auf den Herbst 1957. Die Tinte war an den Rändern verblasst, doch die Handschrift trug noch immer jene eigenwillige Entschlossenheit, an die sie sich aus ihrer Kindheit erinnerte.",
        "Am Abend setzte leichter Regen ein. Sie schloss die Fensterläden, stellte den Wasserkessel auf den Herd und begann, Seite für Seite eine Geschichte zu rekonstruieren, über die in der Familie vierzig Jahre lang geschwiegen worden war.",
    ]
    pages_15 = [
        {"cover": {"kicker": "ROMAN", "title": "Der stille Garten", "subtitle": "Ein Roman aus dem Norden", "author": "Lukas Bergmann"}},
        {"heading": "Impressum", "body": "Suhrkamp Verlag Berlin. Erste Auflage 2022. ISBN 978-3-518-47291-0. Alle Rechte vorbehalten."},
    ]
    for i in range(3, 17):
        pages_15.append({"heading": f"Kapitel {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(de_novel_paras, 3), "page_num": i})
    _make_pdf(p15, pages_spec=pages_15, meta={"title": "Der stille Garten", "author": "Lukas Bergmann"}, toc=[[1, "Kapitel 1", 3], [1, "Kapitel 2", 7], [1, "Kapitel 3", 11]], use_unicode=True)
    p15_dup = out_dir / "Der_Stille_Garten_(z-lib.org).pdf"
    _make_pdf(p15_dup, pages_spec=pages_15, meta={"title": "pdfcoffee.com_der_stille_garten", "author": ""}, use_unicode=True)
    os.utime(p15, (now - 5000, now - 5000))
    os.utime(p15_dup, (now - 5, now - 5))
    labels.append(CaseLabel(
        filename=p15.name, is_book=True, shelf="fiction_narrative", category="non_english_german_novel_canonical",
        expected_title_substrings=["Der stille Garten"], expected_author_substring="Lukas Bergmann",
        load_range=(1.0, 2.4), duplicate_group="garten_mirror", canonical_in_group=True,
    ))
    labels.append(CaseLabel(
        filename=p15_dup.name, is_book=True, shelf="fiction_narrative", category="non_english_german_novel_mirror_dup",
        expected_title_substrings=["Der stille Garten"], expected_author_substring="Lukas Bergmann",
        load_range=(1.0, 2.4), duplicate_group="garten_mirror", canonical_in_group=False,
    ))

    # 16. German Math Textbook -> math_eng (NOT languages!)
    p16 = out_dir / "lineare_algebra_band1.pdf"
    de_math_paras = [
        "Satz 2.5 (Dimensionsformel). Sei f: V -> W eine lineare Abbildung zwischen endlichdimensionalen Vektorräumen über einem Körper K. Dann gilt dim(V) = dim(Kern(f)) + dim(Bild(f)).",
        "Beweis. Wähle eine Basis (u_1, ..., u_r) von Kern(f) und ergänze sie durch Vektoren (v_1, ..., v_s) zu einer Basis von V. Die Bilder f(v_1), ..., f(v_s) sind linear unabhängig und erzeugen Bild(f). Daraus folgt unmittelbar die Behauptung. Q.E.D.",
        "Aufgabe 2.9: Bestimmen Sie die Eigenwerte, das charakteristische Polynom und die Jordan-Normalform der Matrix A in R^{3x3}. Prüfen Sie zudem die Diagonalisierbarkeit über C.",
    ]
    pages_16 = [
        {"cover": {"title": "Lineare Algebra und Analytische Geometrie", "subtitle": "Lehrbuch für Mathematik und Physik", "author": "Prof. Dr. Stefan Richter"}},
        {"heading": "Impressum", "body": "Springer Spektrum Verlag. 4. Auflage. ISBN 978-3-662-61204-0."},
    ]
    for i in range(3, 19):
        pages_16.append({"heading": f"Kapitel {(i-3)//4 + 1}: Vektorräume und Matrizen" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(de_math_paras, 3), "page_num": i})
    _make_pdf(p16, pages_spec=pages_16, meta={"title": "Lineare Algebra und Analytische Geometrie", "author": "Stefan Richter"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p16.name, is_book=True, shelf="math_eng", category="non_english_german_math_textbook",
        expected_title_substrings=["Lineare Algebra"], expected_author_substring="Stefan Richter",
        load_range=(3.0, 5.0),
    ))

    # 17. French Language Workbook -> languages
    p17 = out_dir / "grammaire_progressive_a2.pdf"
    fr_lang_paras = [
        "Leçon 1 : Le passé composé et l'imparfait. On utilise l'imparfait pour décrire une situation ou une habitude dans le passé, et le passé composé pour un événement précis et achevé. Exemple : Il pleuvait quand Marie est arrivée à la gare.",
        "Vocabulaire utile (Niveau A2) : voyager, le billet, la valise, réserver une chambre. Exercice 1 : Conjuguez les verbes entre parenthèses au temps convenable puis vérifiez dans le corrigé.",
        "Dialogue : Bonjour madame, je voudrais réserver deux places pour le train de dix heures pour Lyon. Aller simple ou aller-retour ?",
    ]
    pages_17 = [
        {"cover": {"title": "Grammaire Progressive du Français A2", "subtitle": "Cours, Vocabulaire et Exercices Corrigés", "author": "Claire Moreau"}},
        {"heading": "Sommaire", "body": "Leçon 1: Les temps du passé .... 3\nLeçon 2: Les pronoms compléments .... 7\nLeçon 3: Le futur simple .... 11"},
    ]
    for i in range(3, 15):
        pages_17.append({"heading": f"Leçon {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(fr_lang_paras, 3), "page_num": i})
    _make_pdf(p17, pages_spec=pages_17, meta={"title": "Grammaire Progressive du Français A2", "author": "Claire Moreau"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p17.name, is_book=True, shelf="languages", category="non_english_french_language_workbook",
        expected_title_substrings=["Grammaire Progressive"], expected_author_substring="Claire Moreau",
        load_range=(1.0, 2.5),
    ))

    # 18. Spanish Story Collection -> fiction_narrative
    p18 = out_dir / "cuentos_del_sur.pdf"
    es_fic_paras = [
        "Cuando el tren nocturno cruzó el puente de hierro sobre el río seco, Mateo apoyó la frente contra el vidrio frío y observó las luces dispersas de la sierra. Llevaba diez años sin volver al pueblo donde había aprendido a leer junto al taller de su padre.",
        "En la plaza principal las campanas daban las siete mientras las mujeres abrían las persianas de madera pintada de azul. El aroma del pan recién horneado se mezclaba con la tierra húmeda tras la tormenta de la madrugada.",
        "Nadie recordaba con exactitud en qué año se había plantado el viejo olivo del patio, pero todos repetían que sus ramas habían dado sombra a tres generaciones de vecinos en las tardes lentas de agosto.",
    ]
    pages_18 = [
        {"cover": {"title": "Cuentos del Sur", "subtitle": "Relatos de la Sierra y el Puerto", "author": "Isabel Navarro"}},
        {"heading": "Créditos", "body": "Editorial Alba, Madrid. Primera edición. ISBN 978-84-9065-812-3. Todos los derechos reservados."},
    ]
    for i in range(3, 17):
        pages_18.append({"heading": f"Capítulo {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(es_fic_paras, 3), "page_num": i})
    _make_pdf(p18, pages_spec=pages_18, meta={"title": "Cuentos del Sur", "author": "Isabel Navarro"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p18.name, is_book=True, shelf="fiction_narrative", category="non_english_spanish_fiction",
        expected_title_substrings=["Cuentos del Sur"], expected_author_substring="Isabel Navarro",
        load_range=(1.0, 2.4),
    ))

    # 19. Japanese JLPT N5 Grammar Workbook -> languages
    p19 = out_dir / "nihongo_n5_workbook.pdf"
    jp_lang_paras = [
        "第1課: 日本語の基本文型 (Basic Japanese Sentence Patterns - JLPT N5). 私は学生です (Watashi wa gakusei desu - I am a student). Particle は marks the topic of the sentence while を marks the direct object.",
        "語彙リスト (Vocabulary): 本 (hon - book), 水 (mizu - water), 駅 (eki - station), 食べる (taberu - to eat), 読む (yomu - to read). Practice writing hiragana and katakana daily.",
        "練習問題 (Grammar Exercises): Fill in the correct particle (は, が, を, に, で) in each beginner sentence and review the conjugation table.",
    ]
    pages_19 = [
        {"cover": {"title": "日本語 文法ワークブック N5", "subtitle": "JLPT N5 Grammar and Vocabulary Guide", "author": "Kenji Sato"}},
        {"heading": "目次", "body": "第1課: 基本文型 .... 3\n第2課: 助詞の使い方 .... 7\n第3課: 動詞の活用 .... 11"},
    ]
    for i in range(3, 15):
        pages_19.append({"heading": f"第{(i-3)//4 + 1}課" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(jp_lang_paras, 3), "page_num": i})
    _make_pdf(p19, pages_spec=pages_19, meta={"title": "日本語 文法ワークブック N5", "author": "Kenji Sato"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p19.name, is_book=True, shelf="languages", category="non_english_japanese_workbook",
        expected_title_substrings=["日本語"], expected_author_substring="Kenji Sato",
        load_range=(1.0, 2.5),
    ))

    # =========================================================================
    # C. SCANNED 0-TEXT BOOKS (Distinct scans -> MUST NOT collide as duplicates!)
    # =========================================================================
    p20 = out_dir / "scan_0412.pdf"
    _make_pdf(p20, pages_spec=[{"scan_image": _render_scan_page_image(2000 + k)} for k in range(12)], meta={"title": "Scan 0412", "creator": "Apple Notes Scanner"})
    labels.append(CaseLabel(
        filename=p20.name, is_book=True, shelf="fiction_narrative", category="scanned_zero_text_book_1",
        expected_needs_ocr=True, load_range=(1.0, 3.0),
    ))

    p21 = out_dir / "scan_0998.pdf"
    _make_pdf(p21, pages_spec=[{"scan_image": _render_scan_page_image(2100 + k)} for k in range(12)], meta={"title": "IMG_0998", "creator": "Adobe Scan"})
    labels.append(CaseLabel(
        filename=p21.name, is_book=True, shelf="fiction_narrative", category="scanned_zero_text_book_2",
        expected_needs_ocr=True, load_range=(1.0, 3.0),
    ))

    p22 = out_dir / "CamScanner_09_14_ethics_notes.pdf"
    _make_pdf(p22, pages_spec=[{"scan_image": _render_scan_page_image(2200 + k)} for k in range(14)], meta={"title": "CamScanner 09-14-2025", "creator": "CamScanner"})
    labels.append(CaseLabel(
        filename=p22.name, is_book=True, shelf="philosophy_mind", category="scanned_zero_text_philosophy",
        expected_needs_ocr=True, load_range=(1.0, 3.0),
    ))

    # =========================================================================
    # D. HARD NEGATIVES: ACADEMIC PAPERS (2-col, 1-col long survey, thesis, non-English)
    # =========================================================================

    # 23. 2-column IEEE/ACM style paper (14p, cryptic filename, NO 'arXiv' in filename!)
    p23 = out_dir / "s41586-024-07123.pdf"
    col_l = (
        "Abstract\nWe present HydraConsensus, a partially synchronous Byzantine fault-tolerant protocol achieving optimal two-round commit latency under honest leaders. Prior approaches [1, 4, 7] incur quadratic view-change communication when replicas experience asymmetric packet loss.\n\n"
        "1. Introduction\nModern replicated state machines power distributed ledgers and metadata stores [2]. However, tail latency degrades sharply when straggler nodes delay quorum certificates (Castro et al., 1999; Yin et al., 2019).\n\n"
        "2. System Model\nWe assume n = 3f + 1 processes communicating over authenticated point-to-point links with unknown Global Stabilization Time (GST)."
    )
    col_r = (
        "3. Protocol Design\nEach epoch proceeds through Prepare, Pre-Commit, and Commit phases using threshold BLS signatures [11]. Replicas verify quorum certificates in O(1) pairing operations.\n\n"
        "4. Evaluation\nWe deployed our prototype across 64 geo-distributed AWS regions and measured throughput against HotStuff [12] and Tendermint [15]. HydraConsensus improves median commit latency by 34.2% at 120k tx/s.\n\n"
        "5. Related Work\nByzantine agreement has been studied extensively in synchronous and asynchronous models [3, 8, 14]."
    )
    pages_23 = [
        {
            "header": "ACM Symposium on Operating Systems Principles (SOSP 2024) · DOI: 10.1145/3600006.3613142",
            "title": "Scalable Consensus in Asynchronous Networks",
            "authors": "A. Chen, R. Iyer, M. Kowalski — Stanford University & ETH Zurich ({achen,riyer}@cs.stanford.edu)",
            "two_col": (col_l, col_r),
        }
    ]
    for i in range(2, 13):
        pages_23.append({"two_col": (col_l, col_r)})
    refs_text = "\n".join(f"[{k}] Author{k} et al. Distributed consensus method {k}. In Proceedings of SOSP/OSDI, pp. {10*k}-{10*k+12}, 20{15 + k%10}." for k in range(1, 25))
    pages_23.append({"two_col": ("References\n" + refs_text[:1200], refs_text[1200:])})
    _make_pdf(p23, pages_spec=pages_23, meta={"title": "Scalable Consensus in Asynchronous Networks", "author": "A. Chen, R. Iyer", "producer": "pdfTeX"})
    labels.append(CaseLabel(
        filename=p23.name, is_book=False, shelf="academic_paper", category="hard_negative_2col_systems_paper",
        load_range=(3.0, 5.0),
    ))

    # 24. Long 26-page single-column ML Survey Preprint (hard negative because it's 26p & 1-col!)
    p24 = out_dir / "2403.11284.pdf"
    survey_paras = [
        "We survey recent advances in test-time compute scaling for large reasoning models (Wei et al., 2022; Snell et al., 2024). In Section 3 we categorize verifier-guided search, majority voting, and process reward models across mathematical and coding benchmarks.",
        "Empirical results across MATH-500 and AIME show that allocation of inference FLOPs follows a power law up to verifier saturation [12, 19, 27]. Table 2 compares pass@1 accuracy across six model families under matched latency budgets.",
        "Limitations and Future Work: Our taxonomy focuses on verifiable domains; open-ended synthesis remains underexplored due to reward misspecification [31, 34].",
    ]
    pages_24 = [
        {"heading": "A Comprehensive Survey of Test-Time Scaling in Reasoning Models", "body": "Priya Nair, Thomas Becker, Jun Wu\nDepartment of Computer Science, University of Toronto\n{pnair,tbecker}@cs.toronto.edu\n\nAbstract\nTest-time compute scaling has emerged as an alternative axis to pretraining scale. In this survey paper we systematically review 140 publications from 2022 to 2025, analyze theoretical bounds, and highlight open research problems.\n\nKeywords: test-time compute, chain-of-thought, process reward models, search, LLM reasoning\n\n1. Introduction\n" + survey_paras[0]},
    ]
    for i in range(2, 24):
        pages_24.append({"heading": f"{i}. Section Analysis" if i % 4 == 0 else "", "body": _repeat_paragraphs(survey_paras, 3), "page_num": i})
    pages_24.append({"heading": "References", "body": "\n".join(f"[{k}] Smith et al. Scaling inference compute study {k}. arXiv preprint arXiv:240{k%9}.0{100+k}, 2024." for k in range(1, 32))})
    _make_pdf(p24, pages_spec=pages_24, meta={"title": "2403.11284", "producer": "pdfTeX-1.40.24"})
    labels.append(CaseLabel(
        filename=p24.name, is_book=False, shelf="academic_paper", category="hard_negative_long_1col_survey_paper",
        load_range=(3.0, 5.0),
    ))

    # 25. Economics/Biology Journal Article (10p, 1-col, no 'arXiv', no 'IEEE')
    p25 = out_dir / "je_2025_0419.pdf"
    bio_paras = [
        "We estimate the causal effect of municipal water filtration on infant mortality across 42 industrial cities between 1890 and 1920 using a staggered difference-in-differences estimator (Callaway and Sant'Anna, 2021). Standard errors are clustered at the municipality level.",
        "Robustness checks in Appendix Table A3 confirm that pre-treatment trends are statistically indistinguishable from zero (p = 0.41). Heterogeneity analysis reveals larger declines in densely populated wards.",
    ]
    pages_25 = [
        {"running_header": "Journal of Applied Economics, Vol. 38, No. 2, pp. 214-224 (2025)", "heading": "Clean Water Infrastructure and Urban Mortality: Quasi-Experimental Evidence", "body": "Hannah Lind, David Okafor\nLondon School of Economics · h.lind@lse.ac.uk\nDOI: 10.1093/jae/abz041\n\nAbstract\nUsing newly digitized municipal registries, this article quantifies the mortality impact of sand filtration plants. We find a 28% reduction in typhoid deaths within three years of adoption.\n\nJEL Classification: I15, N31, H54\n\n1. Introduction\n" + bio_paras[0]},
    ]
    for i in range(2, 10):
        pages_25.append({"running_header": "Journal of Applied Economics, Vol. 38", "body": _repeat_paragraphs(bio_paras, 3), "page_num": i})
    pages_25.append({"heading": "References", "body": "Cutler, D. and Miller, G. (2005). The role of public health improvements in health advances. Demography, 42(1), 1-22.\nCallaway, B. and Sant'Anna, P. (2021). Difference-in-differences with multiple time periods. Journal of Econometrics, 225(2), 200-230.\nAlsan, M. and Goldin, C. (2019). Watersheds in child mortality. Journal of Political Economy, 127(2), 586-638."})
    _make_pdf(p25, pages_spec=pages_25, meta={"title": "PII: S0304-4076(25)00041-2", "author": "Hannah Lind"})
    labels.append(CaseLabel(
        filename=p25.name, is_book=False, shelf="academic_paper", category="hard_negative_journal_article",
        load_range=(2.8, 5.0),
    ))

    # =========================================================================
    # E. HARD NEGATIVES: SLIDE DECKS (Beamer, PowerPoint, Keynote, German slides)
    # =========================================================================

    # 26. Beamer LaTeX lecture slides (22p, landscape 4:3, filename has NO 'slides'!)
    p26 = out_dir / "cs320_w05.pdf"
    slides_26 = [
        {"slide": {"title": "CS 320: Dynamic Programming", "bullets": ["Lecture 5 - Fall 2025", "Prof. R. Subramanian", "Department of Computer Science"], "footer": "1 / 22", "title_size": 24, "body_size": 16}},
        {"slide": {"title": "Outline", "bullets": ["- Optimal substructure", "- Overlapping subproblems", "- Memoization vs Tabulation", "- Knapsack & Edit Distance", "- Recurrence complexity"], "footer": "2 / 22", "title_size": 24, "body_size": 16}},
    ]
    for i in range(3, 22):
        slides_26.append({"slide": {"title": f"Subproblem Graph - Example {i-2}", "bullets": ["- Define state dp[i][w]", "- Base case: dp[0][w] = 0", "- Transition: max(take, skip)", "- Runtime: O(nW)"], "footer": f"{i} / 22", "title_size": 24, "body_size": 16}})
    slides_26.append({"slide": {"title": "Summary & Questions?", "bullets": ["- Identify state & transitions first", "- Homework 3 due Friday 11:59 PM", "- Office hours: Thu 2-4 PM"], "footer": "22 / 22", "title_size": 24, "body_size": 16}})
    _make_pdf(p26, pages_spec=slides_26, page_size=(720, 540), meta={"title": "", "creator": "LaTeX with hyperref", "producer": "pdfTeX-1.40.25"})
    labels.append(CaseLabel(
        filename=p26.name, is_book=False, shelf="nonbook_noise", category="hard_negative_beamer_slides",
    ))

    # 27. PowerPoint / Keynote 16:9 corporate deck (16p, filename 'product_review_q4.pdf')
    p27 = out_dir / "product_review_q4.pdf"
    slides_27 = [
        {"slide": {"title": "Q4 Product & Growth Review", "bullets": ["Executive Summary", "November 2025"], "footer": "Confidential"}},
        {"slide": {"title": "Key Metrics Snapshot", "bullets": ["• ARR: $14.2M (+24% YoY)", "• Net Retention: 118%", "• P95 API Latency: 142ms", "• Active Teams: 1,420"], "footer": "Slide 2"}},
    ]
    for i in range(3, 17):
        slides_27.append({"slide": {"title": f"Initiative {i-2}: Roadmap Milestones", "bullets": ["• Ship v2 onboarding flow", "• Reduce churn in SMB cohort", "• Target launch: Q1"], "footer": f"Slide {i}"}})
    _make_pdf(p27, pages_spec=slides_27, page_size=(960, 540), meta={"title": "Presentation1", "creator": "Microsoft PowerPoint for Mac", "producer": "macOS Quartz PDFContext"})
    labels.append(CaseLabel(
        filename=p27.name, is_book=False, shelf="nonbook_noise", category="hard_negative_pptx_16x9_deck",
    ))

    # 28. German Lecture Slides (16p, landscape 16:9, filename 'algo_v04.pdf')
    p28 = out_dir / "algo_v04.pdf"
    slides_28 = [
        {"slide": {"title": "Algorithmen und Datenstrukturen", "bullets": ["Vorlesung 04: Graphen und kürzeste Wege", "Wintersemester 2025/26"], "footer": "Folie 1"}},
    ]
    for i in range(2, 17):
        slides_28.append({"slide": {"title": f"Dijkstra-Algorithmus — Schritt {i-1}", "bullets": ["• Prioritätswarteschlange initialisieren", "• Knoten mit minimaler Distanz wählen", "• Kanten relaxieren", "• Laufzeit O((V + E) log V)"], "footer": f"Folie {i}"}})
    _make_pdf(p28, pages_spec=slides_28, page_size=(792, 445), meta={"title": "Vorlesung 04", "creator": "LibreOffice Impress"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p28.name, is_book=False, shelf="nonbook_noise", category="hard_negative_german_slides",
    ))

    # =========================================================================
    # F. HARD NEGATIVES: ADMIN, LEGAL, FINANCE, EXAMS, SYLLABI, CV, MANUALS, NON-ENGLISH
    # =========================================================================

    # 29. University Course Syllabus (6p, filename 'fall2025_cs229.pdf' — NO 'syllabus' in filename!)
    p29 = out_dir / "fall2025_cs229.pdf"
    syl_body = (
        "CS 229: Machine Learning — Course Information (Fall 2025)\n"
        "Instructor: Prof. A. Mehta | Office Hours: Mon/Wed 3:00-4:30 PM, Room 314\n"
        "Prerequisites: Linear Algebra, Probability, Python\n"
        "Grading Policy: Homework Assignments 40%, Midterm Exam 25%, Final Project 35%\n"
        "Late Policy: 3 free late days across the semester. Academic Integrity: Honor Code applies strictly.\n\n"
        "Weekly Schedule:\n"
        "Week 1: Supervised Learning & Linear Regression\n"
        "Week 2: Logistic Regression & Generalized Linear Models\n"
        "Week 3: Support Vector Machines & Kernels\n"
        "Week 4: Neural Networks & Backpropagation\n"
        "Week 5: Midterm Examination"
    )
    _make_pdf(p29, pages_spec=[{"heading": "Course Syllabus & Grading Policy" if i == 0 else f"Weekly Schedule (cont. {i})", "body": syl_body, "page_num": i + 1} for i in range(6)], meta={"title": "CS229 Fall 2025"})
    labels.append(CaseLabel(
        filename=p29.name, is_book=False, shelf="nonbook_noise", category="hard_negative_syllabus",
    ))

    # 30. Exam Question Paper (6p, filename 'ee204_2024.pdf')
    p30 = out_dir / "ee204_2024.pdf"
    exam_body = (
        "END-SEMESTER EXAMINATION — NOVEMBER 2024\n"
        "Course Code: EE-204 (Signals and Systems) | Max Marks: 100 | Time Allowed: 3 Hours\n"
        "Instructions: Attempt ALL five questions. Figures to the right indicate full marks. Calculators are permitted.\n\n"
        "Q1. (a) Determine whether the discrete-time system y[n] = x[2n] is linear, time-invariant, and causal. [10 Marks]\n"
        "    (b) Compute the circular convolution of x[n] = {1, 2, 0, 1} and h[n] = {2, 2, 1, 1}. [10 Marks]\n\n"
        "Q2. (a) State and prove the Parseval's relation for continuous-time Fourier transform. [10 Marks]\n"
        "    (b) Find the inverse Z-transform of X(z) = 1 / (1 - 1.5z^-1 + 0.5z^-2) for ROC |z| > 1. [10 Marks]"
    )
    _make_pdf(p30, pages_spec=[{"heading": "Examination Question Paper" if i == 0 else f"Section {i+1}", "body": exam_body, "page_num": i + 1} for i in range(6)], meta={"title": "EE204_Exam_2024"})
    labels.append(CaseLabel(
        filename=p30.name, is_book=False, shelf="nonbook_noise", category="hard_negative_exam_paper",
    ))

    # 31. Bank / Financial Statement + Invoice Pack (6p, filename 'statement_march.pdf')
    p31 = out_dir / "statement_march.pdf"
    rows = "\n".join(
        f"2025-03-{d:02d}   TXN{88410+d}   ACH PAYMENT VENDOR #{d:02d}   DR $1,{100+d*37:03d}.45   BAL $42,{900-d*19:03d}.12"
        for d in range(1, 22)
    )
    inv_body = (
        "ACCOUNT STATEMENT & TAX INVOICE SUMMARY\n"
        "Account Number: 0041-8892-3310 | IFSC/Routing: 021000021 | Statement Period: 01 Mar 2025 - 31 Mar 2025\n"
        "GSTIN: 27AAACA1234F1Z5 | Invoice No: INV-2025-0391 | Due Date: 15 Apr 2025\n"
        "Opening Balance: $45,120.00 | Total Debits: $12,480.55 | Total Credits: $9,840.00 | Amount Due: $2,640.55\n\n"
        + rows
    )
    _make_pdf(p31, pages_spec=[{"heading": "Monthly Statement" if i == 0 else "Transaction Ledger", "body": inv_body, "page_num": i + 1} for i in range(6)], meta={"title": "Statement 2025-03"})
    labels.append(CaseLabel(
        filename=p31.name, is_book=False, shelf="nonbook_noise", category="hard_negative_bank_statement",
    ))

    # 32. Academic CV / Resume (5p, filename 'jane_doe_2025.pdf')
    p32 = out_dir / "jane_doe_2025.pdf"
    cv_body = (
        "JANE DOE — CURRICULUM VITAE\n"
        "Email: jane.doe@university.edu | Phone: +1-555-019-2834 | GitHub: github.com/janedoe\n\n"
        "EDUCATION\n"
        "Ph.D. in Computer Science, Carnegie Mellon University (2020 - 2025)\n"
        "B.Tech in Electrical Engineering, IIT Bombay (2016 - 2020), GPA: 9.4/10\n\n"
        "WORK EXPERIENCE\n"
        "Research Intern, DeepMind London (Summer 2024)\n"
        "Software Engineer, Stripe Inc. (2020 - 2021)\n\n"
        "SELECTED PUBLICATIONS & AWARDS\n"
        "- Best Paper Honorable Mention, NeurIPS 2024\n"
        "- Graduate Fellowship Award, 2023\n"
        "SKILLS: Python, C++, PyTorch, CUDA, Distributed Systems\n"
        "REFERENCES: Available upon request."
    )
    _make_pdf(p32, pages_spec=[{"heading": "Curriculum Vitae" if i == 0 else "Publications & Service", "body": cv_body, "page_num": i + 1} for i in range(5)], meta={"title": "Jane Doe CV"})
    labels.append(CaseLabel(
        filename=p32.name, is_book=False, shelf="nonbook_noise", category="hard_negative_resume_cv",
    ))

    # 33. Legal Contract / Master Services Agreement (12p, filename 'agreement_signed.pdf')
    p33 = out_dir / "agreement_signed.pdf"
    legal_body = (
        "MASTER SERVICES AGREEMENT AND NON-DISCLOSURE TERMS\n"
        "THIS AGREEMENT is entered into as of January 15, 2025, by and between Acme Corp ('Client') and Meridian Labs LLC ('Provider').\n\n"
        "WHEREAS, Client desires to engage Provider to perform certain consulting services; and\n"
        "NOW, THEREFORE, in consideration of the mutual covenants hereinafter set forth, the parties agree as follows:\n\n"
        "1. DEFINITIONS. 'Confidential Information' shall mean any non-public technical or business data disclosed hereunder.\n"
        "2. LIMITATION OF LIABILITY & INDEMNIFICATION. Neither party shall be liable for indirect, incidental, or consequential damages.\n"
        "3. GOVERNING LAW. This Agreement shall be governed by the laws of the State of Delaware. IN WITNESS WHEREOF, the parties have executed this Agreement."
    )
    _make_pdf(p33, pages_spec=[{"heading": "Master Services Agreement" if i == 0 else f"Article {i+1}: Covenants", "body": legal_body, "page_num": i + 1} for i in range(12)], meta={"title": "MSA_Executed_2025"})
    labels.append(CaseLabel(
        filename=p33.name, is_book=False, shelf="nonbook_noise", category="hard_negative_legal_contract",
    ))

    # 34. Hardware Datasheet / Quick Reference (10p, filename 'stm32_quickref.pdf')
    p34 = out_dir / "stm32_quickref.pdf"
    ds_body = (
        "STM32H743xI — 32-bit Arm Cortex-M7 Microcontroller Datasheet (DS12110 Rev 8)\n"
        "Operating Voltage: 1.62 V to 3.6 V | Max Clock: 480 MHz | Flash: 2 MB | Package: LQFP144 / UFBGA176\n\n"
        "Absolute Maximum Ratings & Electrical Characteristics:\n"
        "Symbol  Parameter                     Min    Typ    Max    Unit\n"
        "VDD     Standard operating voltage    1.62   3.30   3.60   V\n"
        "TA      Ambient temperature           -40    25     85     C\n"
        "IDD     Run mode supply current       —      118    145    mA\n"
        "VOH     Output high voltage           2.40   —      3.60   V\n\n"
        "Ordering Information, Pinout Definitions, ESD Ratings, FCC Compliance, RoHS Notice, and Warranty Disclaimer."
    )
    _make_pdf(p34, pages_spec=[{"heading": "Product Datasheet" if i == 0 else f"Electrical Tables ({i})", "body": ds_body, "page_num": i + 1} for i in range(10)], meta={"title": "DS12110"})
    labels.append(CaseLabel(
        filename=p34.name, is_book=False, shelf="nonbook_noise", category="hard_negative_hardware_datasheet",
    ))

    # 35. Corporate Annual Financial Filing / 10-K style report (14p, filename 'acme_fy25.pdf')
    p35 = out_dir / "acme_fy25.pdf"
    corp_body = (
        "FORM 10-K ANNUAL REPORT — FISCAL YEAR ENDED DECEMBER 31, 2025\n"
        "Consolidated Statements of Operations (in $ millions, except per share data)\n"
        "Total Revenue: $4,820.4 (FY24: $4,110.2) | Gross Profit: $3,102.8 | Operating Income: $612.4 | Adjusted EBITDA: $894.0\n"
        "Diluted Earnings Per Share (EPS): $2.48 | Cash and Cash Equivalents: $1,940.5 | Total Liabilities: $2,110.3\n\n"
        "Item 1A. Risk Factors & Forward-Looking Statements\n"
        "This annual report contains forward-looking statements within the meaning of Section 27A of the Securities Act of 1933. "
        "Actual results may differ materially due to macroeconomic volatility, foreign exchange fluctuations, and regulatory changes."
    )
    _make_pdf(p35, pages_spec=[{"heading": "Annual Financial Report FY25" if i == 0 else f"Consolidated Financial Tables ({i})", "body": corp_body, "page_num": i + 1} for i in range(14)], meta={"title": "FY25 Annual Report"})
    labels.append(CaseLabel(
        filename=p35.name, is_book=False, shelf="nonbook_noise", category="hard_negative_annual_financial_report",
    ))

    # 36. Non-English Hard Negative: German Prüfungsordnung / Modulhandbuch (8p)
    p36 = out_dir / "po_informatik_2025.pdf"
    de_po_body = (
        "MODULHANDBUCH UND PRÜFUNGSORDNUNG — B.SC. INFORMATIK (WS 2025/26)\n"
        "Modulnummer: INF-204 | Leistungspunkte: 6 ECTS | Arbeitsaufwand: 180 Stunden | Turnus: Jedes Wintersemester\n"
        "Prüfungsleistung: Klausur (120 Minuten) | Zulassungsvoraussetzung: Bestandene Übungsblätter (50%)\n"
        "Modulverantwortlicher: Studiendekanat Informatik | Regelstudienzeit: 6 Semester\n"
        "Studienverlaufsplan: Semester 1 (30 ECTS), Semester 2 (30 ECTS), Semester 3 (30 ECTS)."
    )
    _make_pdf(p36, pages_spec=[{"heading": "Modulhandbuch Informatik" if i == 0 else f"Modulbeschreibung {i}", "body": de_po_body, "page_num": i + 1} for i in range(8)], meta={"title": "Modulhandbuch_2025"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p36.name, is_book=False, shelf="nonbook_noise", category="hard_negative_german_modulhandbuch",
    ))

    # 37. Non-English Hard Negative: Hindi Exam Question Paper (6p, Devanagari)
    p37 = out_dir / "paper_2025.pdf"
    hi_exam_body = (
        "वार्षिक परीक्षा प्रश्न पत्र — 2025\n"
        "विषय: भौतिक विज्ञान (कक्षा 12) | पूर्णांक: 80 | समय: 3 घंटे\n"
        "सामान्य निर्देश: सभी प्रश्न अनिवार्य हैं। प्रत्येक प्रश्न के अंक दाईं ओर अंकित हैं। प्रवेश पत्र साथ लाना अनिवार्य है।\n\n"
        "प्रश्न 1. (क) विद्युत फ्लक्स की परिभाषा लिखिए तथा गौस का प्रमेय सिद्ध कीजिए। [5 अंक]\n"
        "       (ख) संधारित्र की धारिता किन कारकों पर निर्भर करती है? [3 अंक]\n\n"
        "प्रश्न 2. किरचॉफ के नियमों की व्याख्या कीजिए और व्हीटस्टोन सेतु का संतुलन प्रतिबंध प्राप्त कीजिए। [5 अंक]"
    )
    _make_pdf(p37, pages_spec=[{"heading": "परीक्षा प्रश्न पत्र" if i == 0 else f"खण्ड {i+1}", "body": hi_exam_body, "page_num": i + 1} for i in range(6)], meta={"title": "Exam_2025"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p37.name, is_book=False, shelf="nonbook_noise", category="hard_negative_hindi_exam_paper",
    ))

    # 38. Non-English Hard Negative: Hindi Government Circular / Tender Notice (5p)
    p38 = out_dir / "notice_441.pdf"
    hi_notice_body = (
        "कार्यालय आदेश एवं निविदा सूचना संख्या: 441/2025-26\n"
        "दिनांक: 14 मार्च 2025 | अंतिम तिथि: 30 मार्च 2025 | कुल अनुमानित राशि: रु. 14,50,000/-\n"
        "अधिसूचना: सर्वसाधारण को सूचित किया जाता है कि निम्नलिखित सामग्री आपूर्ति हेतु मुहरबंद निविदाएँ आमंत्रित की जाती हैं।\n"
        "क्रम सं.  विवरण               मात्रा   दर (रु.)    कुल राशि (रु.)\n"
        "1.        डेस्कटॉप कंप्यूटर      25      48,000     12,00,000\n"
        "2.        लेजर प्रिंटर          10      25,000      2,50,000\n"
        "हस्ताक्षर: प्रशासनिक अधिकारी, क्रय विभाग"
    )
    _make_pdf(p38, pages_spec=[{"heading": "निविदा सूचना" if i == 0 else "शर्तें एवं नियम", "body": hi_notice_body, "page_num": i + 1} for i in range(5)], meta={"title": "Notice 441"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p38.name, is_book=False, shelf="nonbook_noise", category="hard_negative_hindi_tender_notice",
    ))

    # 39. Non-English Hard Negative: French Course Syllabus (6p)
    p39 = out_dir / "cours_info.pdf"
    fr_syl_body = (
        "PROGRAMME DU COURS ET MODALITÉS D'ÉVALUATION — SEMESTRE 2\n"
        "Code du cours: INFO-302 | Crédits ECTS: 6 | Responsable: Prof. M. Laurent\n"
        "Évaluation: Contrôle continu 40%, Examen final 60% | Emploi du temps: Mardi 10h-12h, Salle B204\n"
        "Calendrier des séances:\n"
        "Semaine 1: Introduction aux bases de données relationnelles\n"
        "Semaine 2: Algèbre relationnelle et SQL\n"
        "Semaine 3: Normalisation et transactions ACID"
    )
    _make_pdf(p39, pages_spec=[{"heading": "Programme du cours" if i == 0 else f"Calendrier ({i})", "body": fr_syl_body, "page_num": i + 1} for i in range(6)], meta={"title": "INFO302_Programme"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p39.name, is_book=False, shelf="nonbook_noise", category="hard_negative_french_syllabus",
    ))

    # 40. Non-English Hard Negative: Spanish Final Exam (6p)
    p40 = out_dir / "final_2025.pdf"
    es_exam_body = (
        "EXAMEN FINAL — CONVOCATORIA ORDINARIA JUNIO 2025\n"
        "Asignatura: Estadística Aplicada | Duración: 2 horas 30 minutos | Puntuación máxima: 10 puntos\n"
        "Instrucciones: Responda todas las preguntas con claridad. No se permite el uso de dispositivos electrónicos.\n\n"
        "Pregunta 1 (2.5 puntos): Calcule el intervalo de confianza al 95% para la media poblacional.\n"
        "Pregunta 2 (2.5 puntos): Plantee el contraste de hipótesis y obtenga el p-valor correspondiente.\n"
        "Pregunta 3 (5.0 puntos): Ajuste el modelo de regresión lineal múltiple e interprete los residuos."
    )
    _make_pdf(p40, pages_spec=[{"heading": "Examen Final" if i == 0 else f"Bloque {i+1}", "body": es_exam_body, "page_num": i + 1} for i in range(6)], meta={"title": "Examen_Junio_2025"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p40.name, is_book=False, shelf="nonbook_noise", category="hard_negative_spanish_exam",
    ))

    # 41. Scanned 0-text explicit invoice & scanned 0-text 16:9 slide deck -> nonbook_noise!
    p41 = out_dir / "scanned_invoice_2025.pdf"
    _make_pdf(p41, pages_spec=[{"scan_image": _render_scan_page_image(4100 + k, receipt=True)} for k in range(5)], meta={"title": "Invoice Scan 2025"})
    labels.append(CaseLabel(
        filename=p41.name, is_book=False, shelf="nonbook_noise", category="hard_negative_scanned_invoice",
        expected_needs_ocr=True,
    ))

    p42 = out_dir / "deck_export_images.pdf"
    _make_pdf(p42, pages_spec=[{"scan_image": _render_scan_page_image(4200 + k, landscape=True)} for k in range(14)], page_size=(960, 540), meta={"title": "Exported Deck"})
    labels.append(CaseLabel(
        filename=p42.name, is_book=False, shelf="nonbook_noise", category="hard_negative_scanned_landscape_slides",
        expected_needs_ocr=True,
    ))

    # 43. Lab Assignment Sheet (6p, CS topic — must NOT be falsely labeled cs_ml book!)
    p43 = out_dir / "hw04_cache_simulator.pdf"
    lab_body = (
        "CS 3410 — Homework Assignment 4: Cache Simulator\n"
        "Due Date: Friday, October 24, 2025 at 11:59 PM via Gradescope | Weight: 12% of final grade\n"
        "Submission Instructions: Submit cache.c and README.txt. Late submissions incur 10% penalty per day.\n\n"
        "Problem 1 (30 points): Implement a set-associative LRU cache simulator in C.\n"
        "Problem 2 (40 points): Measure miss rates on trace1.txt and trace2.txt.\n"
        "Grading Rubric: Correctness 70 pts, Memory leaks (Valgrind) 15 pts, Code style 15 pts."
    )
    _make_pdf(p43, pages_spec=[{"heading": "Homework Assignment 4" if i == 0 else f"Task {i+1}", "body": lab_body, "page_num": i + 1} for i in range(6)], meta={"title": "HW04"})
    labels.append(CaseLabel(
        filename=p43.name, is_book=False, shelf="nonbook_noise", category="hard_negative_cs_homework_sheet",
    ))

    # 44. Short 8-page Poetry / Stoic Chapbook (positive short book — tests not over-rejecting short books)
    p44 = out_dir / "evening_meditations.pdf"
    chap_paras = [
        "When the rain settles into the courtyard stones, put aside the ledger of grievances you carried through the afternoon. Most of what seemed urgent at noon shrinks to ordinary proportions by evening.",
        "Speak plainly when a decision demands courage, and keep silent when anger asks only for applause. A steady mind is built not in grand speeches, but in small acts of patience nobody records.",
        "Before sleeping, ask three quiet questions: What did I do well today? Where did haste outrun judgment? What single task deserves my undivided attention tomorrow morning?",
    ]
    pages_44 = [
        {"cover": {"title": "Evening Notes on Steadiness", "subtitle": "Short Reflections for Quiet Hours", "author": "A. Sen"}},
        {"heading": "Contents", "body": "Part I: Morning Restraint .... 3\nPart II: Noon Clarity .... 5\nPart III: Evening Audit .... 7"},
    ]
    for i in range(3, 9):
        pages_44.append({"heading": f"Part {['I','II','III'][(i-3)//2]}" if (i - 3) % 2 == 0 else "", "body": _repeat_paragraphs(chap_paras, 3), "page_num": i})
    _make_pdf(p44, pages_spec=pages_44, meta={"title": "Evening Notes on Steadiness", "author": "A. Sen"})
    labels.append(CaseLabel(
        filename=p44.name, is_book=True, shelf="philosophy_mind", category="hard_positive_short_chapbook",
        expected_title_substrings=["Evening Notes on Steadiness"], expected_author_substring="A. Sen",
        load_range=(1.0, 2.3),
    ))

    # 45. Dense ML/AI Book with no embedded TOC and ISBN in front matter
    p45 = out_dir / "deep_probabilistic_models.pdf"
    ml_paras = [
        "Variational inference reframes intractable Bayesian posterior computation as an optimization problem. By maximizing the Evidence Lower Bound (ELBO), we minimize the Kullback-Leibler divergence between a tractable variational family q_phi(z|x) and the true posterior p_theta(z|x).",
        "Score-based diffusion models gradually perturb data with Gaussian noise along a stochastic differential equation and learn the time-dependent score function grad_x log p_t(x) via denoising score matching. Reverse-time sampling integrates the probability flow ODE.",
        "Transformer architectures rely on scaled dot-product self-attention with rotary positional embeddings and layer normalization. Understanding KV-cache memory bandwidth explains why autoregressive decoding is memory-bound at small batch sizes.",
    ]
    pages_45 = [
        {"cover": {"title": "Probabilistic Deep Learning", "subtitle": "Variational Inference, Diffusion, and Attention", "author": "Dr. Vikram Rao"}},
        {"heading": "Copyright", "body": "ISBN 978-0-262-04811-2. MIT Technical Press. First Printing 2025."},
    ]
    for i in range(3, 21):
        pages_45.append({"heading": f"Chapter {(i-3)//6 + 1}: Generative Models" if (i - 3) % 6 == 0 else "", "body": _repeat_paragraphs(ml_paras, 4), "page_num": i})
    _make_pdf(p45, pages_spec=pages_45, meta={"title": "9780262048112", "author": ""})
    labels.append(CaseLabel(
        filename=p45.name, is_book=True, shelf="cs_ml", category="hard_positive_isbn_meta_title_ml_book",
        expected_title_substrings=["Probabilistic Deep Learning"], expected_author_substring="Vikram Rao",
        load_range=(2.8, 4.8),
    ))

    # 46. Another Academic Paper (Physics / Math arXiv preprint with equations, 12p, cryptic filename)
    p46 = out_dir / "gr_qc_2411.pdf"
    phys_paras = [
        "We compute the next-to-leading-order post-Newtonian waveform phase for eccentric compact binary inspirals using effective field theory methods (Goldberger and Rothstein, 2006; Porto et al., 2016). Our analytic expressions match numerical relativity simulations to within 10^-4 radians.",
        "Section 3 derives the tail-of-tail hereditary flux integral in harmonic coordinates. Comparisons with LIGO-Virgo-KAGRA detector sensitivity curves indicate measurable phase shifts for eccentricities e_0 > 0.05 [9, 14, 21].",
    ]
    pages_46 = [
        {"heading": "Eccentric Binary Inspiral Waveforms at Third Post-Newtonian Order", "body": "M. Alvarez, S. Chakraborty\nMax Planck Institute for Gravitational Physics · malvarez@aei.mpg.de\n\nAbstract\nWe derive closed-form gravitational-wave phasing formulas for spinning eccentric binaries in the post-Newtonian expansion. We validate our results against surrogate numerical waveforms.\n\n1. Introduction\n" + phys_paras[0]},
    ]
    for i in range(2, 11):
        pages_46.append({"body": _repeat_paragraphs(phys_paras, 3), "page_num": i})
    pages_46.append({"heading": "References", "body": "\n".join(f"[{k}] Blanchet et al. Gravitational radiation from post-Newtonian sources {k}. Living Rev. Relativ., 201{k%9}." for k in range(1, 20))})
    _make_pdf(p46, pages_spec=pages_46, meta={"title": "draft_eccentric_v3.pdf", "producer": "pdfTeX"})
    labels.append(CaseLabel(
        filename=p46.name, is_book=False, shelf="academic_paper", category="hard_negative_physics_paper",
        load_range=(3.4, 5.0),
    ))

    # 47. Hard Positive: Landscape Architecture Essay Book (dense prose + ISBN + chapters -> MUST NOT be rejected as slides!)
    p47 = out_dir / "timber_and_light.pdf"
    arch_paras = [
        "Timber architecture across northern valleys responds first to snow load, prevailing winter winds, and the drying rhythm of cedar and larch. Before a single beam is raised, master carpenters read the grain of felled trunks to decide which timber belongs under compression and which should span an open hall.",
        "Daylight enters vernacular courtyards obliquely through deep eaves and slatted screens, softening midday glare into calm interior gradients. Modern concrete towers frequently ignore these microclimatic lessons, relying instead on mechanical cooling to compensate for unshaded glass facades.",
        "Walk slowly through an old civic library at four in the afternoon and notice how acoustic hush and warm proportion invite prolonged concentration. Built form shapes attention as powerfully as any written rule.",
    ]
    pages_47 = [
        {"cover": {"title": "Timber, Shade, and Quiet Rooms", "subtitle": "Essays on Vernacular Architecture and Craft", "author": "Haruto Watanabe"}},
        {"heading": "Copyright", "body": "ISBN 978-0-500-34399-1. First Edition. Published by Cedar & Stone Press. All rights reserved."},
        {"heading": "Contents", "body": "Chapter 1: Reading the Grain .... 4\nChapter 2: Courtyards and Daylight .... 9\nChapter 3: Rooms Built for Attention .... 14"},
    ]
    for i in range(4, 19):
        pages_47.append({"heading": f"Chapter {(i-4)//5 + 1}: Architectural Craft" if (i - 4) % 5 == 0 else "", "body": _repeat_paragraphs(arch_paras, 4), "page_num": i})
    _make_pdf(p47, pages_spec=pages_47, page_size=(792, 595), meta={"title": "Timber, Shade, and Quiet Rooms", "author": "Haruto Watanabe"})
    labels.append(CaseLabel(
        filename=p47.name, is_book=True, shelf="philosophy_mind", category="hard_positive_landscape_essay_book",
        expected_title_substrings=["Timber, Shade, and Quiet Rooms"], expected_author_substring="Haruto Watanabe",
        load_range=(1.2, 2.8),
    ))

    # 48. Hard Positive: Two-column Physics/Engineering Textbook (2-col portrait, ISBN, chapters -> MUST NOT be rejected as paper!)
    p48 = out_dir / "electromagnetism_textbook.pdf"
    em_l = (
        "Chapter 4: Maxwell Equations in Matter\nWhen an electric field penetrates a dielectric medium, bound molecular dipoles align partially with the applied field, inducing polarization P and bound surface charge density sigma_b = P . n.\n\n"
        "The electric displacement field D = epsilon_0 E + P simplifies Gauss's law to div(D) = rho_free, allowing us to compute fields in symmetric capacitors without tracking microscopic dipoles."
    )
    em_r = (
        "Example 4.3: A spherical dielectric shell of inner radius a and outer radius b carries a free charge Q at the center. Find D, E, and the bound charge densities everywhere.\n\n"
        "Problem 4.11: Derive the boundary conditions for normal D and tangential E across an interface between two linear dielectrics of permittivities epsilon_1 and epsilon_2."
    )
    pages_48 = [
        {"cover": {"title": "Principles of Electromagnetism", "subtitle": "Undergraduate Textbook with Worked Examples", "author": "Prof. David Halstead"}},
        {"heading": "Copyright", "body": "ISBN 978-0-19-872410-9. Third Edition. Oxford Engineering Textbooks. All rights reserved."},
        {"heading": "Contents", "body": "Chapter 1: Electrostatics .... 4\nChapter 2: Magnetostatics .... 9\nChapter 3: Induction .... 14\nChapter 4: Maxwell Equations .... 18"},
    ]
    for i in range(4, 23):
        pages_48.append({"two_col": (em_l, em_r)})
    _make_pdf(
        p48, pages_spec=pages_48,
        meta={"title": "Principles of Electromagnetism", "author": "David Halstead"},
        toc=[[1, "Chapter 1: Electrostatics", 4], [1, "Chapter 2: Magnetostatics", 9], [1, "Chapter 3: Induction", 14], [1, "Chapter 4: Maxwell Equations", 18]],
    )
    labels.append(CaseLabel(
        filename=p48.name, is_book=True, shelf="math_eng", category="hard_positive_2col_textbook",
        expected_title_substrings=["Principles of Electromagnetism"], expected_author_substring="David Halstead",
        load_range=(2.8, 4.8),
    ))

    # 49. Hard Negative: Non-English (German) Academic Research Paper (12p)
    p49 = out_dir / "gi_2025_studie.pdf"
    de_paper_paras = [
        "In dieser empirischen Studie untersuchen wir die Energieeffizienz von Quantisierungsverfahren für neuronale Sprachmodelle auf eingebetteten Prozessoren (Müller et al., 2023; Schmidt et al., 2024). Die Messungen zeigen eine Reduktion des Stromverbrauchs um 41% bei vernachlässigbarem Genauigkeitsverlust [4, 9].",
        "Abschnitt 3 beschreibt den Versuchsaufbau sowie die statistische Signifikanzanalyse über zwölf Benchmark-Datensätze [11, 14].",
    ]
    pages_49 = [
        {"heading": "Energieeffiziente Quantisierung für Eingebettete Sprachmodelle", "body": "L. Weber, F. Hoffmann\nTechnische Universität München · weber@in.tum.de · DOI: 10.18420/inf2025_42\n\nZusammenfassung\nDieser Beitrag präsentiert eine systematische Evaluation von 4-Bit-Quantisierung auf ARM-Hardware.\n\nSchlüsselwörter: Quantisierung, Energieeffizienz, Sprachmodelle, Eingebettete Systeme\n\n1. Einleitung\n" + de_paper_paras[0]},
    ]
    for i in range(2, 11):
        pages_49.append({"body": _repeat_paragraphs(de_paper_paras, 3), "page_num": i})
    pages_49.append({"heading": "Literaturverzeichnis", "body": "\n".join(f"[{k}] Autor{k} et al. Effiziente Inferenz {k}. GI-Jahrestagung Informatik, S. {10*k}-{10*k+8}, 202{k%5}." for k in range(1, 18))})
    _make_pdf(p49, pages_spec=pages_49, meta={"title": "gi_2025_42.pdf", "producer": "pdfTeX"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=p49.name, is_book=False, shelf="academic_paper", category="hard_negative_german_academic_paper",
        load_range=(3.0, 5.0),
    ))

    # 50. Hard Non-Duplicate: Second book by SAME author (Clara Mendel), same page count, different story!
    p50 = out_dir / "the_salt_orchard.pdf"
    fic2_paras = [
        "By late September the apricot trees along the southern terrace had dropped their bitter fruit into the dry grass. Jonas spent his mornings mending the stone irrigation channel while his sister sorted crates of glass jars in the cellar.",
        "Every Tuesday the mail boat brought newspapers from the mainland along with crates of olive oil and nails. On the last Tuesday of autumn, it brought a wooden cello case addressed to a musician nobody in the cove had seen since the war.",
        "At twilight they carried lanterns down to the salt flats and listened to the tide turn beneath the wooden pilings. Nothing in the valley hurried, yet everything quietly altered from one equinox to the next.",
    ]
    pages_50 = [
        {"cover": {"title": "THE SALT ORCHARD", "subtitle": "A NOVELLA", "author": "BY CLARA MENDEL"}},
        {"heading": "Copyright", "body": "Copyright 2025 Clara Mendel. A work of fiction. ISBN 978-0-385-54999-8."},
    ]
    for i in range(3, 17):
        pages_50.append({"heading": f"Chapter {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(fic2_paras, 4), "page_num": i})
    _make_pdf(p50, pages_spec=pages_50, meta={"title": "The Salt Orchard", "author": "Clara Mendel"})
    labels.append(CaseLabel(
        filename=p50.name, is_book=True, shelf="fiction_narrative", category="hard_positive_same_author_non_duplicate",
        expected_title_substrings=["The Salt Orchard"], expected_author_substring="Clara Mendel",
        load_range=(1.0, 2.2),
    ))

    return labels


async def evaluate_benchmark(corpus_dir: Path, labels: list[CaseLabel]) -> dict[str, Any]:
    """Run LibraryStore.scan_folders (offline) on the benchmark corpus and compute metrics."""
    with tempfile.TemporaryDirectory(prefix="folio_bench_db_") as tmp:
        tmp_path = Path(tmp)
        store = lib_mod.LibraryStore(data_dir=tmp_path / "data", memory_dir=tmp_path / "mem")
        stats = await store.scan_folders(
            [corpus_dir],
            sarvam=None,
            min_pages=4,
            max_files=100,
            clear_existing=True,
        )
        state = store.get_library_state()

    all_rows = state["books"] + state["filtered"] + state["duplicates"]
    by_fn = {r["filename"]: r for r in all_rows}
    by_id = {r["id"]: r for r in all_rows}

    # 1. Book vs Non-book metrics (on non-duplicate items, or all items via is_book)
    tp = fp = tn = fn = 0
    cls_errors: list[dict[str, Any]] = []
    # 2. Shelf bucketing accuracy
    shelf_correct = 0
    shelf_total = 0
    shelf_errors: list[dict[str, Any]] = []
    # 3. Cognitive load calibration (on books & academic_papers with ranges)
    load_ok = 0
    load_total = 0
    load_errors: list[dict[str, Any]] = []
    # 4. Metadata accuracy (title & author on canonical books)
    title_ok = 0
    title_total = 0
    title_errors: list[dict[str, Any]] = []
    author_ok = 0
    author_total = 0
    author_errors: list[dict[str, Any]] = []
    # 5. needs_ocr accuracy
    ocr_ok = 0
    ocr_total = 0
    ocr_errors: list[dict[str, Any]] = []

    for lab in labels:
        row = by_fn.get(lab.filename)
        if not row:
            cls_errors.append({"filename": lab.filename, "error": "MISSING_FROM_SCAN"})
            continue

        pred_book = bool(row["is_book"])
        if lab.is_book and pred_book:
            tp += 1
        elif lab.is_book and not pred_book:
            fn += 1
            cls_errors.append({
                "filename": lab.filename, "category": lab.category,
                "expected": f"book/{lab.shelf}", "got": f"nonbook/{row['shelf']} (p={row['is_book_prob']})",
            })
        elif not lab.is_book and pred_book:
            fp += 1
            cls_errors.append({
                "filename": lab.filename, "category": lab.category,
                "expected": f"nonbook/{lab.shelf}", "got": f"book/{row['shelf']} (p={row['is_book_prob']})",
            })
        else:
            tn += 1

        # Shelf accuracy (skip duplicate copies so we don't double-count)
        if not lab.duplicate_group or lab.canonical_in_group:
            shelf_total += 1
            if row["shelf"] == lab.shelf:
                shelf_correct += 1
            else:
                shelf_errors.append({
                    "filename": lab.filename, "category": lab.category,
                    "expected_shelf": lab.shelf, "got_shelf": row["shelf"], "is_book": pred_book,
                })

            # needs_ocr check
            ocr_total += 1
            if bool(row["needs_ocr"]) == lab.expected_needs_ocr:
                ocr_ok += 1
            else:
                ocr_errors.append({
                    "filename": lab.filename, "expected_needs_ocr": lab.expected_needs_ocr,
                    "got_needs_ocr": bool(row["needs_ocr"]), "avg_chars": row["avg_chars"],
                })

            # Cognitive load check (books & papers)
            if lab.is_book or lab.shelf == "academic_paper":
                load_total += 1
                lo, hi = lab.load_range
                cl = float(row["cognitive_load"])
                if lo <= cl <= hi:
                    load_ok += 1
                else:
                    load_errors.append({
                        "filename": lab.filename, "expected_range": [lo, hi], "got": cl, "shelf": row["shelf"],
                    })

            # Title accuracy
            if lab.expected_title_substrings:
                title_total += 1
                t_actual = (row.get("title") or "").strip()
                if all(sub.lower() in t_actual.lower() for sub in lab.expected_title_substrings):
                    title_ok += 1
                else:
                    title_errors.append({
                        "filename": lab.filename, "expected": lab.expected_title_substrings, "got": t_actual,
                    })

            # Author accuracy
            if lab.expected_author_substring:
                author_total += 1
                a_actual = (row.get("author") or "").strip()
                if lab.expected_author_substring.lower() in a_actual.lower():
                    author_ok += 1
                else:
                    author_errors.append({
                        "filename": lab.filename, "expected": lab.expected_author_substring, "got": a_actual,
                    })

    # 6. Duplicate detection & canonical winner evaluation
    dup_groups: dict[str, list[CaseLabel]] = {}
    for lab in labels:
        if lab.duplicate_group:
            dup_groups.setdefault(lab.duplicate_group, []).append(lab)

    dup_tp = dup_fn = dup_fp = 0
    canonical_correct = 0
    dup_errors: list[dict[str, Any]] = []
    expected_dup_fns: set[str] = set()
    for gname, members in dup_groups.items():
        canon_lab = next(m for m in members if m.canonical_in_group)
        copy_labs = [m for m in members if not m.canonical_in_group]
        canon_row = by_fn.get(canon_lab.filename)
        if canon_row and canon_row.get("duplicate_of") is None:
            canonical_correct += 1
        else:
            dup_errors.append({"group": gname, "error": "WRONG_CANONICAL", "canonical_fn": canon_lab.filename, "got_dup_of": canon_row.get("duplicate_of") if canon_row else None})
        for cl in copy_labs:
            expected_dup_fns.add(cl.filename)
            crow = by_fn.get(cl.filename)
            if crow and crow.get("duplicate_of") and by_id.get(crow["duplicate_of"], {}).get("filename") == canon_lab.filename:
                dup_tp += 1
            elif crow and crow.get("duplicate_of"):
                dup_tp += 1  # flagged as dup, though wrong canonical (already penalized above)
            else:
                dup_fn += 1
                dup_errors.append({"group": gname, "error": "MISSED_DUPLICATE", "copy_fn": cl.filename})

    for lab in labels:
        if lab.filename in expected_dup_fns:
            continue
        if lab.duplicate_group and lab.canonical_in_group:
            continue
        row = by_fn.get(lab.filename)
        if row and row.get("duplicate_of"):
            dup_fp += 1
            target_fn = by_id.get(row["duplicate_of"], {}).get("filename")
            dup_errors.append({"error": "FALSE_DUPLICATE", "filename": lab.filename, "flagged_as_dup_of": target_fn})

    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    f1 = 2 * prec * rec / max(1e-9, prec + rec)
    dup_prec = dup_tp / max(1, dup_tp + dup_fp)
    dup_rec = dup_tp / max(1, dup_tp + dup_fn)

    return {
        "total_pdfs": len(labels),
        "scanned_total": stats["scanned_total"],
        "elapsed_s": stats["elapsed_s"],
        "book_vs_nonbook": {
            "tp": tp, "fp": fp, "tn": tn, "fn": fn,
            "accuracy": round((tp + tn) / max(1, tp + fp + tn + fn), 4),
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "errors": cls_errors,
        },
        "shelf_bucketing": {
            "correct": shelf_correct, "total": shelf_total,
            "accuracy": round(shelf_correct / max(1, shelf_total), 4),
            "errors": shelf_errors,
        },
        "cognitive_load": {
            "in_range": load_ok, "total": load_total,
            "accuracy": round(load_ok / max(1, load_total), 4),
            "errors": load_errors,
        },
        "metadata": {
            "title_correct": title_ok, "title_total": title_total,
            "title_accuracy": round(title_ok / max(1, title_total), 4),
            "title_errors": title_errors,
            "author_correct": author_ok, "author_total": author_total,
            "author_accuracy": round(author_ok / max(1, author_total), 4),
            "author_errors": author_errors,
        },
        "needs_ocr": {
            "correct": ocr_ok, "total": ocr_total,
            "accuracy": round(ocr_ok / max(1, ocr_total), 4),
            "errors": ocr_errors,
        },
        "duplicates": {
            "tp": dup_tp, "fp": dup_fp, "fn": dup_fn,
            "precision": round(dup_prec, 4),
            "recall": round(dup_rec, 4),
            "canonical_correct": canonical_correct,
            "canonical_total": len(dup_groups),
            "errors": dup_errors,
        },
    }


def build_holdout_stress_corpus(out_dir: Path) -> list[CaseLabel]:
    """16 unseen, adversarial out-of-distribution PDFs to stress-test generalization."""
    out_dir.mkdir(parents=True, exist_ok=True)
    labels: list[CaseLabel] = []
    now = time.time()

    # H1. Portrait sparse slide handout with Ghostscript producer (no 'slide' in filename or creator!)
    h1 = out_dir / "talk_handout.pdf"
    h1_pages = [
        {"slide": {"title": "Scaling Vector Search", "bullets": ["Engineering All-Hands", "October 2025", "Search Infra Team"], "title_size": 26, "body_size": 18}},
    ]
    for i in range(2, 15):
        h1_pages.append({"slide": {"title": f"Architecture Tradeoff {i-1}", "bullets": ["• HNSW graph memory overhead", "• IVF-PQ recall vs latency", "• Quantize embeddings to int8", "• Shard by tenant ID"], "title_size": 24, "body_size": 18}})
    _make_pdf(h1, pages_spec=h1_pages, page_size=(595, 842), meta={"title": "", "producer": "GPL Ghostscript 10.02"})
    labels.append(CaseLabel(filename=h1.name, is_book=False, shelf="nonbook_noise", category="holdout_portrait_stripped_slides"))

    # H2. Nature/Science 2-col Letter WITHOUT standalone 'Abstract' heading!
    h2 = out_dir / "letter_09111.pdf"
    nat_l = (
        "Room-temperature quantum coherence in engineered nitrogen-vacancy diamond arrays has long been limited by dipolar spin bath noise (1, 2). Here we demonstrate dynamical decoupling sequences achieving a 14-fold extension in T2 coherence across 128 coupled qubits.\n\n"
        "Fig. 1 | Coherence decay curves measured at 295 K across varying pulse spacings tau. Error bars represent one standard deviation across 10^4 repetitions (3, 4)."
    )
    nat_r = (
        "Our experimental apparatus integrates microwave coplanar waveguides directly onto isotopically purified 12C diamond substrates (Methods). Compared to prior demonstrations (5-8), the observed gate fidelity reaches 99.4%.\n\n"
        "These findings open a pathway toward scalable solid-state quantum sensors operating without cryogenic cooling (9, 10)."
    )
    h2_pages = [{
        "header": "Nature | Vol 641 | 15 May 2025 | DOI: 10.1038/s41586-025-09111-x | Received: 14 January 2025; Accepted: 8 May 2025",
        "title": "Extended Room-Temperature Spin Coherence in Diamond Qubit Arrays",
        "authors": "S. Patel, L. Zhang, K. Osei — Department of Physics, MIT, Cambridge, MA, USA",
        "two_col": (nat_l, nat_r),
    }]
    for _ in range(4):
        h2_pages.append({"two_col": (nat_l, nat_r)})
    h2_refs = "\n".join(f"{k}. Author{k} et al. Quantum spin dynamics {k}. Nature Phys. 19, {100+k}-{108+k} (2024)." for k in range(1, 18))
    h2_pages.append({"two_col": ("References\n" + h2_refs[:900], h2_refs[900:])})
    _make_pdf(h2, pages_spec=h2_pages, meta={"title": "s41586-025-09111-x", "producer": "pdfTeX"})
    labels.append(CaseLabel(filename=h2.name, is_book=False, shelf="academic_paper", category="holdout_nature_letter_no_abstract", load_range=(3.2, 5.0)))

    # H3. PhD Dissertation / Thesis (44p, has Chapter 1..4 AND Abstract + dissertation boilerplate -> academic_paper)
    h3 = out_dir / "thesis_final_approved.pdf"
    th_paras = [
        "In this thesis we investigate sparse mixture-of-experts routing stability under distributed pipeline parallelism (Fedus et al., 2022; Lepikhin et al., 2021). Load-balancing auxiliary losses frequently conflict with token specialization across multilingual corpora [4, 11].",
        "We formulate an optimal-transport router and prove convergence bounds under mild Lipschitz assumptions on the gating logits [15, 22]. Experiments on 7B and 30B parameter models demonstrate 18% faster step times.",
    ]
    h3_pages = [
        {"cover": {"title": "Stable Routing in Sparse Mixture-of-Experts Transformers", "subtitle": "A dissertation submitted in partial fulfillment of the requirements for the degree of Doctor of Philosophy", "author": "By Rohan Deshpande"}},
        {"heading": "Committee & Abstract", "body": "Dissertation Committee Chair: Prof. E. Vance, Stanford University.\n\nAbstract\nSparse Mixture-of-Experts architectures decouple model capacity from per-token FLOPs, yet suffer from router collapse and communication imbalance. This dissertation introduces balanced transport routing."},
        {"heading": "Table of Contents", "body": "Chapter 1: Introduction .... 4\nChapter 2: Background .... 14\nChapter 3: Transport Routing .... 24\nChapter 4: Empirical Evaluation .... 34\nReferences .... 43"},
    ]
    for i in range(4, 43):
        h3_pages.append({"heading": f"Chapter {(i-4)//10 + 1}: Routing Analysis" if (i - 4) % 10 == 0 else "", "body": _repeat_paragraphs(th_paras, 3), "page_num": i})
    h3_pages.append({"heading": "References", "body": "\n".join(f"[{k}] Researcher{k} et al. Sparse routing study {k}. In NeurIPS, 2023." for k in range(1, 25))})
    _make_pdf(h3, pages_spec=h3_pages, meta={"title": "thesis_final_approved.pdf", "producer": "pdfTeX"})
    labels.append(CaseLabel(filename=h3.name, is_book=False, shelf="academic_paper", category="holdout_phd_dissertation", load_range=(3.2, 5.0)))

    # H4. IETF RFC Specification (16p -> nonbook_noise or academic_paper, NOT a book)
    h4 = out_dir / "rfc9114.pdf"
    rfc_body = (
        "Internet Engineering Task Force (IETF) | Request for Comments: 9114 | Category: Standards Track | ISSN: 2070-1721\n"
        "Status of This Memo: This is an Internet Standards Track document. This document is a product of the Internet Engineering Task Force (IETF).\n"
        "1. Introduction: HTTP/3 maps HTTP semantics onto the QUIC transport protocol. Endpoints MUST validate frame lengths and SHOULD close the connection with H3_FRAME_ERROR on malformed payloads.\n"
        "2. Stream Types: Control streams, QPACK encoder streams, and request streams are unidirectional or bidirectional per RFC 9000.\n"
        "Normative References: [RFC9000], [RFC9110], [RFC2119]. Informative References: [RFC7540]."
    )
    _make_pdf(h4, pages_spec=[{"heading": "RFC 9114: HTTP/3" if i == 0 else f"Section {i+1}: Protocol Requirements", "body": rfc_body, "page_num": i + 1} for i in range(16)], meta={"title": "RFC 9114"})
    labels.append(CaseLabel(filename=h4.name, is_book=False, shelf="nonbook_noise", category="holdout_ietf_rfc"))

    # H5. Travel Itinerary & Flight E-Ticket Pack (5p)
    h5 = out_dir / "trip_nov2025.pdf"
    trip_body = (
        "ELECTRONIC TICKET RECEIPT & TRAVEL ITINERARY\n"
        "Booking Reference / PNR: XK94LQ | Ticket Number: 098-2418902311 | Passenger: ARSHDEEP SINGH\n"
        "Flight AI-101 | Departure: DEL Terminal 3 — 14 Nov 2025 02:15 | Arrival: LHR Terminal 2 — 14 Nov 2025 06:45\n"
        "Boarding Gate: Closes 45 mins prior | Seat: 14A | Check-in Baggage: 23 kg | Cabin: Economy\n"
        "Hotel Confirmation #HT-88412 | Check-in: 14 Nov 2025 | Check-out: 18 Nov 2025 | Total Fare Paid: INR 74,820.00"
    )
    _make_pdf(h5, pages_spec=[{"heading": "Flight & Hotel Itinerary" if i == 0 else f"Voucher Page {i+1}", "body": trip_body, "page_num": i + 1} for i in range(5)], meta={"title": "E-Ticket Confirmation"})
    labels.append(CaseLabel(filename=h5.name, is_book=False, shelf="nonbook_noise", category="holdout_travel_itinerary"))

    # H6. Medical Lab Diagnostic Report (5p)
    h6 = out_dir / "lab_results_oct.pdf"
    med_body = (
        "CLINICAL PATHOLOGY & DIAGNOSTIC LABORATORY REPORT\n"
        "Patient Name: R. Kumar | Sample ID: LAB-2025-99412 | Collection Date: 12 Oct 2025 | Referred By: Dr. S. Verma\n"
        "Test Name                  Observed Value    Unit      Biological Reference Interval\n"
        "Hemoglobin (Hb)            14.2              g/dL      13.0 - 17.0\n"
        "Fasting Blood Glucose      92.0              mg/dL     70.0 - 100.0\n"
        "HbA1c (HPLC)               5.3               %         4.0 - 5.6\n"
        "Total Cholesterol          178.0             mg/dL     < 200.0\n"
        "Verified By: Consultant Pathologist, MD. End of Report."
    )
    _make_pdf(h6, pages_spec=[{"heading": "Laboratory Diagnostic Report" if i == 0 else "Biochemistry Panel", "body": med_body, "page_num": i + 1} for i in range(5)], meta={"title": "Lab Report"})
    labels.append(CaseLabel(filename=h6.name, is_book=False, shelf="nonbook_noise", category="holdout_medical_lab_report"))

    # H7. Hardware / Appliance User Manual (14p)
    h7 = out_dir / "espresso_barista_manual.pdf"
    man_body = (
        "BARISTA EXPRESS ESPRESSO MACHINE — MODEL BES870XL — INSTRUCTION BOOKLET & USER MANUAL\n"
        "IMPORTANT SAFEGUARDS: Read all instructions before operating this appliance. Do not immerse power cord or plug in water.\n"
        "Technical Specifications: Voltage 220-240V ~ 50Hz | Power 1850W | Water Tank Capacity 2.0 L | Weight 10.4 kg\n"
        "Troubleshooting Guide: If espresso drips slowly, check grind coarseness and descale the thermocoil. Clean steam wand immediately after frothing milk.\n"
        "Two-Year Limited Product Warranty & Customer Service Contact Information."
    )
    _make_pdf(h7, pages_spec=[{"heading": "User Manual & Safeguards" if i == 0 else f"Care & Troubleshooting ({i})", "body": man_body, "page_num": i + 1} for i in range(14)], meta={"title": "BES870XL Manual"})
    labels.append(CaseLabel(filename=h7.name, is_book=False, shelf="nonbook_noise", category="holdout_appliance_manual"))

    # H8. Public-domain classic novel WITHOUT ISBN, Publisher, or TOC + Noisy OCR Near-Duplicate!
    h8 = out_dir / "gutenberg_classic.pdf"
    tm_paras = [
        "The Time Traveller was expounding a recondite matter to us. His grey eyes shone and twinkled, and his usually pale face was flushed and animated. The fire burned brightly, and the soft radiance of the incandescent lights in the lilies of silver caught the bubbles that flashed and passed in our glasses.",
        "Our chairs, being his patents, embraced and caressed us rather than submitted to be sat upon, and there was that luxurious after-dinner atmosphere when thought runs gracefully free of the trammels of precision. He put it to us in this way, marking the points with a lean forefinger.",
        "Clearly any real body must have extension in four directions: it must have Length, Breadth, Thickness, and Duration. Through a natural infirmity of the flesh we incline to overlook this fact, though there are really four dimensions, three which we call the three planes of Space, and a fourth, Time.",
    ]
    h8_pages = [
        {"cover": {"title": "THE TIME MACHINE", "subtitle": "An Invention", "author": "H. G. WELLS"}},
    ]
    for i in range(2, 20):
        h8_pages.append({"heading": f"Chapter {(i-2)//4 + 1}" if (i - 2) % 4 == 0 else "", "body": _repeat_paragraphs(tm_paras, 4), "page_num": i})
    _make_pdf(h8, pages_spec=h8_pages, meta={"title": "", "author": ""})
    os.utime(h8, (now - 4000, now - 4000))
    labels.append(CaseLabel(
        filename=h8.name, is_book=True, shelf="fiction_narrative", category="holdout_public_domain_no_isbn",
        expected_title_substrings=["The Time Machine"], expected_author_substring="H. G. Wells",
        load_range=(1.0, 2.5), duplicate_group="time_machine_ocr", canonical_in_group=True,
    ))

    # H9. Noisy OCR re-saved copy of H8 (~6% OCR typos + 1 extra scan cover page)
    def _ocr_corrupt(txt: str) -> str:
        words = txt.split(" ")
        out = []
        for idx, w in enumerate(words):
            if idx % 17 == 5 and len(w) > 4:
                out.append(w.replace("e", "c", 1).replace("i", "l", 1))
            else:
                out.append(w)
        return " ".join(out)

    h9 = out_dir / "Time_Machine_OCR_scan.pdf"
    h9_pages = [{"heading": "Digitized Copy", "body": "Scanned from library archive."}]
    for sp in h8_pages:
        if "body" in sp:
            sp2 = dict(sp)
            sp2["body"] = _ocr_corrupt(sp["body"])
            h9_pages.append(sp2)
        else:
            h9_pages.append(sp)
    _make_pdf(h9, pages_spec=h9_pages, meta={"title": "OCR Output", "author": ""})
    os.utime(h9, (now - 5, now - 5))
    labels.append(CaseLabel(
        filename=h9.name, is_book=True, shelf="fiction_narrative", category="holdout_noisy_ocr_neardup",
        expected_title_substrings=["The Time Machine"], expected_author_substring="H. G. Wells",
        load_range=(1.0, 2.5), duplicate_group="time_machine_ocr", canonical_in_group=False,
    ))

    # H10. Code-heavy Programming Cookbook (high short-line & symbol density -> MUST stay cs_ml book!)
    h10 = out_dir / "python_cookbook_ch.pdf"
    code_body = (
        "Recipe 4.2: Building a Bounded Async Worker Pool\n"
        "Problem: You want to process thousands of network tasks concurrently without overwhelming downstream sockets or exhausting memory.\n\n"
        "Solution: Use asyncio.Queue with a fixed maxsize and a pool of worker coroutines:\n"
        "    async def worker(q: asyncio.Queue, results: list) -> None:\n"
        "        while True:\n"
        "            item = await q.get()\n"
        "            try:\n"
        "                res = await fetch_record(item)\n"
        "                results.append(res)\n"
        "            finally:\n"
        "                q.task_done()\n\n"
        "Discussion: Backpressure naturally propagates to the producer when q.put() awaits free capacity. "
        "Combining timeouts with structured cancellation via asyncio.TaskGroup avoids leaked background tasks in production Python services."
    )
    h10_pages = [
        {"cover": {"title": "Python Systems Cookbook", "subtitle": "Recipes for Async IO, Profiling, and Packaging", "author": "Arjun Nair"}},
        {"heading": "Copyright", "body": "ISBN 978-1-098-14201-8. Published by Foundry Technical Books. All rights reserved."},
    ]
    for i in range(3, 19):
        h10_pages.append({"heading": f"Chapter {(i-3)//4 + 1}: Concurrency Recipes" if (i - 3) % 4 == 0 else "", "body": code_body + "\n\n" + code_body, "page_num": i})
    _make_pdf(h10, pages_spec=h10_pages, meta={"title": "Python Systems Cookbook", "author": "Arjun Nair"})
    labels.append(CaseLabel(
        filename=h10.name, is_book=True, shelf="cs_ml", category="holdout_code_heavy_cookbook",
        expected_title_substrings=["Python Systems Cookbook"], expected_author_substring="Arjun Nair",
        load_range=(2.0, 3.8),
    ))

    # H11. Narrative History Book (NOT fiction, NOT mind, NOT tech -> fiction_narrative!)
    h11 = out_dir / "silk_road_history.pdf"
    hist_paras = [
        "Across the arid oases between Samarkand and Chang'an, Sogdian merchants carried bolts of woven silk, cobalt glass, spices, and letters of credit stitched into saddlebags. Empires rose and collapsed along the steppe frontier, yet the caravanserais kept their wells open to travelers of every creed.",
        "In the seventh century, Buddhist pilgrims walked westward through the Pamir passes alongside diplomats and horse traders, translating manuscripts by oil lamp in monastic libraries carved into sandstone cliffs.",
        "Trade along these overland corridors was never a single highway, but a shifting web of mountain tracks, seasonal markets, and maritime feeder routes linking the Indian Ocean to the Mediterranean world.",
    ]
    h11_pages = [
        {"cover": {"title": "Caravans of the Silk Road", "subtitle": "A History of Merchants, Empires, and Ideas", "author": "Nadia Al-Mansoor"}},
        {"heading": "Copyright", "body": "ISBN 978-0-300-25891-4. First Edition. Published by Meridian Historical Press."},
    ]
    for i in range(3, 19):
        h11_pages.append({"heading": f"Chapter {(i-3)//4 + 1}: Oasis Cities" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(hist_paras, 4), "page_num": i})
    _make_pdf(h11, pages_spec=h11_pages, meta={"title": "Caravans of the Silk Road", "author": "Nadia Al-Mansoor"})
    labels.append(CaseLabel(
        filename=h11.name, is_book=True, shelf="fiction_narrative", category="holdout_narrative_history",
        expected_title_substrings=["Caravans of the Silk Road"], expected_author_substring="Nadia Al-Mansoor",
        load_range=(1.0, 2.5),
    ))

    # H12. Native French Novel (MUST be fiction_narrative, NOT languages!)
    h12 = out_dir / "chemins_de_pierre.pdf"
    fr_nov_paras = [
        "La pluie battait les ardoises du vieux moulin depuis le lever du jour. Henri posa sa lanterne sur la table de chêne et contempla la vallée brumeuse où la rivière grossissait entre les saules penchés.",
        "Depuis son retour de Marseille, personne au village ne lui avait posé de questions sur les années passées en mer. Les voisins saluaient d'un signe de tête devant la boulangerie, respectant ce silence têtu qui entourait la maison de pierre.",
        "Vers le soir, une lettre glissée sous la porte réveilla soudain le souvenir d'un port oublié et d'une promesse faite vingt ans plus tôt sous les arcades du quai.",
    ]
    h12_pages = [
        {"cover": {"kicker": "ROMAN", "title": "Les Chemins de Pierre", "subtitle": "Une chronique de la vallée", "author": "Julien Delacroix"}},
        {"heading": "Mentions légales", "body": "Éditions Gallimard, Paris. ISBN 978-2-07-298412-6. Tous droits réservés."},
    ]
    for i in range(3, 17):
        h12_pages.append({"heading": f"Chapitre {(i-3)//4 + 1}" if (i - 3) % 4 == 0 else "", "body": _repeat_paragraphs(fr_nov_paras, 3), "page_num": i})
    _make_pdf(h12, pages_spec=h12_pages, meta={"title": "Les Chemins de Pierre", "author": "Julien Delacroix"}, use_unicode=True)
    labels.append(CaseLabel(
        filename=h12.name, is_book=True, shelf="fiction_narrative", category="holdout_native_french_novel",
        expected_title_substrings=["Les Chemins de Pierre"], expected_author_substring="Julien Delacroix",
        load_range=(1.0, 2.4),
    ))

    # H13. Bengali Short Story Book (unseen Indic script -> fiction_narrative!)
    h13 = out_dir / "golpoguchho.pdf"
    bn_paras = [
        "বর্ষার সন্ধ্যায় নদীর ঘাটে ছোট নৌকাটি বাঁধা ছিল। পোস্টমাস্টার বারান্দায় বসিয়া দূরের বাঁশবনের দিকে চাহিয়া থাকিতেন, আর রতন উঠানে প্রদীপ জ্বালিয়া রাখিত।",
        "গ্রামের মেঠো পথ দিয়া বৃষ্টির জল গড়াইয়া যাইতেছিল। শহরের কোলাহল হইতে বহু দূরে এই শান্ত পল্লীতে জীবনের প্রতিটি দিন যেন ধীরে ধীরে প্রবাহিত হয়।",
        "রাত্রি গভীর হইলে ঝিঁঝিঁর ডাক শোনা যাইত এবং আকাশের মেঘ সরিয়া গেলে জ্যোৎস্না আসিয়া পুরাতন আমগাছের পাতায় পড়িত।",
    ]
    h13_pages = [
        {"cover": {"title": "গল্পগুচ্ছ", "subtitle": "নির্বাচিত বাংলা ছোটগল্প", "author": "রবীন্দ্রনাথ ঠাকুর"}},
        {"heading": "প্রকাশনা", "body": "বিশ্বভারতী প্রকাশন, কলকাতা। ISBN 978-81-7522-410-1।"},
    ]
    for i in range(3, 15):
        h13_pages.append({"heading": f"অধ্যায় {(i-3)//3 + 1}" if (i - 3) % 3 == 0 else "", "body": _repeat_paragraphs(bn_paras, 3), "page_num": i})
    _make_pdf(h13, pages_spec=h13_pages, meta={"title": "", "author": ""}, use_unicode=True)
    labels.append(CaseLabel(
        filename=h13.name, is_book=True, shelf="fiction_narrative", category="holdout_bengali_stories",
        expected_title_substrings=["গল্পগুচ্ছ"], expected_author_substring="রবীন্দ্রনাথ",
        load_range=(1.0, 2.5),
    ))

    # H14. Quantitative Finance / Stochastic Calculus Textbook -> math_eng
    h14 = out_dir / "stochastic_calculus_finance.pdf"
    qf_paras = [
        "Theorem 5.2 (Ito's Formula). Let W_t be a standard Brownian motion on a filtered probability space (Omega, F, {F_t}, P), and let X_t satisfy the stochastic differential equation dX_t = mu_t dt + sigma_t dW_t. For any twice continuously differentiable function f(t, x), df(t, X_t) = (f_t + mu_t f_x + 0.5 sigma_t^2 f_xx) dt + sigma_t f_x dW_t.",
        "By Girsanov's theorem, passing to the equivalent martingale measure Q eliminates the drift premium and yields the Black-Scholes partial differential equation for European derivative pricing. Proof follows from quadratic variation convergence.",
    ]
    h14_pages = [
        {"cover": {"title": "Stochastic Calculus for Quantitative Finance", "subtitle": "Martingales, Diffusion, and Derivative Pricing", "author": "Prof. S. Shreve"}},
        {"heading": "Copyright", "body": "ISBN 978-0-387-40101-0. Springer Finance Textbooks. All rights reserved."},
    ]
    for i in range(3, 21):
        h14_pages.append({"heading": f"Chapter {(i-3)//6 + 1}: Martingale Pricing" if (i - 3) % 6 == 0 else "", "body": _repeat_paragraphs(qf_paras, 4), "page_num": i})
    _make_pdf(h14, pages_spec=h14_pages, meta={"title": "9780387401010_final", "author": ""})
    labels.append(CaseLabel(
        filename=h14.name, is_book=True, shelf="math_eng", category="holdout_stochastic_calculus_textbook",
        expected_title_substrings=["Stochastic Calculus"], expected_author_substring="Shreve",
        load_range=(3.2, 4.9),
    ))

    # H15. Author ABOVE Title (Penguin Classic layout) + blank PDF metadata
    h15 = out_dir / "stoic_letters.pdf"
    seneca_paras = [
        "Set yourself free for your own sake; gather and save your time, which till lately has been forced from you, or filched away, or has merely slipped from your hands. The largest portion of our life passes while we are doing ill, a goodly share while we are doing nothing, and the whole while we are doing that which is beside the purpose.",
        "Do not fear poverty or exile before it arrives; we suffer more often in imagination than in reality. Hold fast to calm reason, examine your own habits without flattery, and practice contentment with modest fare.",
    ]
    h15_doc = fitz.open()
    cov = h15_doc.new_page(width=595, height=842)
    cov.insert_textbox(fitz.Rect(64, 96, 531, 165), "LUCIUS ANNAEUS SENECA", fontsize=15, fontname="hebo", align=fitz.TEXT_ALIGN_CENTER)
    cov.insert_textbox(fitz.Rect(64, 300, 531, 470), "LETTERS FROM A STOIC", fontsize=38, fontname="tibo", align=fitz.TEXT_ALIGN_CENTER)
    cov.insert_textbox(fitz.Rect(88, 480, 507, 550), "Selected Moral Epistles on Time and Tranquility", fontsize=14, fontname="tiit", align=fitz.TEXT_ALIGN_CENTER)
    cov.insert_textbox(fitz.Rect(64, 750, 531, 795), "CLASSICAL EDITION", fontsize=12, fontname="hebo", align=fitz.TEXT_ALIGN_CENTER)
    for i in range(2, 15):
        pg = h15_doc.new_page(width=595, height=842)
        if (i - 2) % 4 == 0:
            pg.insert_textbox(fitz.Rect(60, 58, 535, 110), f"Letter {(i-2)//4 + 1}: On Saving Time", fontsize=18, fontname="tibo")
        pg.insert_textbox(fitz.Rect(60, 120, 535, 780), _repeat_paragraphs(seneca_paras, 4), fontsize=11.5, fontname="tiro", lineheight=1.45)
    h15_doc.save(h15, deflate=True, garbage=3)
    h15_doc.close()
    labels.append(CaseLabel(
        filename=h15.name, is_book=True, shelf="philosophy_mind", category="holdout_author_above_title",
        expected_title_substrings=["Letters from a Stoic"], expected_author_substring="Seneca",
        load_range=(1.2, 2.6),
    ))

    # H16. Non-fiction Mind/Craft book WITHOUT ISBN (self-published indie essay book)
    h16 = out_dir / "calm_builder.pdf"
    cb_paras = [
        "Decision fatigue arrives quietly when you leave twenty trivial choices unresolved before breakfast. Automating small routines preserves mental energy for the two genuinely hard judgment calls that define a week of creative work.",
        "Good habits outlast bursts of willpower because they lower activation friction. Keep a plain notebook beside your desk, close unrelated tabs before writing, and measure progress by finished artifacts rather than hours spent feeling busy.",
    ]
    h16_pages = [
        {"cover": {"title": "The Calm Builder", "subtitle": "Field Notes on Focus, Habits, and Deep Work", "author": "Siddharth Joshi"}},
    ]
    for i in range(2, 15):
        h16_pages.append({"heading": f"Chapter {(i-2)//4 + 1}: Lowering Friction" if (i - 2) % 4 == 0 else "", "body": _repeat_paragraphs(cb_paras, 4), "page_num": i})
    _make_pdf(h16, pages_spec=h16_pages, meta={"title": "The Calm Builder", "author": "Siddharth Joshi"})
    labels.append(CaseLabel(
        filename=h16.name, is_book=True, shelf="philosophy_mind", category="holdout_indie_mind_no_isbn",
        expected_title_substrings=["The Calm Builder"], expected_author_substring="Siddharth Joshi",
        load_range=(1.1, 2.6),
    ))

    return labels


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "main"
    with tempfile.TemporaryDirectory(prefix="folio_bench_corpus_") as tmp:
        if mode == "holdout":
            corpus_dir = Path(tmp) / "holdout"
            labels = build_holdout_stress_corpus(corpus_dir)
            report = asyncio.run(evaluate_benchmark(corpus_dir, labels))
        elif mode == "all":
            c1 = Path(tmp) / "main"
            c2 = Path(tmp) / "holdout"
            l1 = build_benchmark_corpus(c1)
            l2 = build_holdout_stress_corpus(c2)
            report = {
                "main_54": asyncio.run(evaluate_benchmark(c1, l1)),
                "holdout_16": asyncio.run(evaluate_benchmark(c2, l2)),
            }
        else:
            corpus_dir = Path(tmp) / "corpus"
            labels = build_benchmark_corpus(corpus_dir)
            report = asyncio.run(evaluate_benchmark(corpus_dir, labels))
        print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
