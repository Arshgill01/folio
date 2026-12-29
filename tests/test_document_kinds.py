"""Synthetic fixtures and negative controls for non-book document kinds, shelf cues, and title hygiene.

Tests general structural cues for:
- Official / institutional policy reports (with and without ISBN)
- Hardware datasheets
- Technical standards / normative specifications
- Corporate shareholder / annual investor letters
alongside negative controls (real books *about* hardware, annual reports, standards, and policy),
zero-text scanned books, shelf disambiguation, and title extraction hygiene.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pymupdf as fitz

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import triage as tr


def _make_pdf(
    path: Path,
    pages_text: list[str | list[tuple[float, str]]],
    *,
    metadata: dict[str, str] | None = None,
    toc: list[list[Any]] | None = None,
    landscape: bool = False,
) -> Path:
    doc = fitz.open()
    w, h = (792, 612) if landscape else (595, 842)
    for item in pages_text:
        pg = doc.new_page(width=w, height=h)
        if isinstance(item, str):
            if item:
                pg.insert_textbox(fitz.Rect(50, 50, w - 50, h - 50), item, fontsize=11.0)
        else:
            y = 55.0
            for fsz, line in item:
                rect = fitz.Rect(50, y, w - 50, min(h - 40, y + max(24.0, fsz * 2.2)))
                pg.insert_textbox(rect, line, fontsize=fsz)
                y += max(22.0, fsz * 1.65)
    if metadata:
        doc.set_metadata(metadata)
    if toc:
        doc.set_toc(toc)
    doc.save(path)
    doc.close()
    return path


def _probe_and_classify(path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    doc = fitz.open(path)
    try:
        probe = tr.extract_pdf_signals(doc, path)
    finally:
        doc.close()
    probe["filename"] = path.name
    tags = tr.extract_structural_tags(probe)
    pred = tr.classify_probe(probe)
    return probe, tags, pred


def test_official_policy_reports_rejected_with_and_without_isbn(tmp_path: Path):
    # 1. Policy strategy report without ISBN
    p1_pages = [
        [(22.0, "National Strategy for Clean Mobility"), (12.0, "Discussion Paper")],
        "This page has been intentionally left blank.",
        (
            "Acknowledgments\n"
            "In writing this report, the advisory committee and working group members made valuable contributions.\n"
            "Special contribution in the production of this report is gratefully acknowledged."
        ),
        (
            "Contents\n"
            "1. Executive Summary 5\n"
            "2. Background and Context 8\n"
            "3. Way Forward 14\n"
            "4. Actions for the Government 18\n"
            "Appendix I 22"
        ),
        "1. Executive Summary\n" + ("National transit electrification requires coordinated public investment and charging corridors. " * 14),
    ] + [
        f"Section {i}\n" + ("Policy recommendations and public infrastructure timelines across urban corridors are analyzed here. " * 16)
        for i in range(6, 25)
    ]
    rep1 = _make_pdf(
        tmp_path / "clean_mobility_strategy.pdf",
        p1_pages,
        toc=[[1, "Executive Summary", 5], [1, "Background and Context", 8], [1, "Way Forward", 14], [1, "Actions for the Government", 18]],
    )
    probe1, tags1, pred1 = _probe_and_classify(rep1)
    assert pred1["is_book"] is False
    assert pred1["shelf"] == "nonbook_noise"
    assert "executive_summary_report" in tags1["tags"]
    # Prism fusion guardrail also blocks a borderline false positive
    fused1 = tr.fuse_prism_triage(probe1, 0.72, "philosophy_mind", 2.0)
    assert fused1["is_book"] is False and fused1["shelf"] == "nonbook_noise"

    # 2. Institutional policy report WITH ISBN, DOI, blank pages, and Word internal bookmarks
    p2_pages = [
        [(20.0, "Rural Water Access Framework"), (12.0, "October 2025")],
        "",
        "Rural Water Access Framework\nPublishing Agency: National Policy Council\nISBN: 978-0-12-345678-9\nDOI: 10.12345/policy.2025\nSuggested Citation: Rao, A. 2025. Rural Water Access Framework.",
        "",
        "",
        "",
        "Acknowledgements\nWe are grateful to the working group members for their contributions to this report and all experts associated with this report.",
        "Abbreviations\nWSP Water Supply Program\nNGO Non-Governmental Organization\nGDP Gross Domestic Product",
        "1. Executive Summary\n2. Background and Context\n3. Policy Recommendations\n4. Action Plan",
        "1 Executive Summary\n" + ("Expanding rural piped water coverage requires diversified district financing and maintenance models. " * 14),
    ] + [
        f"{i} Policy Analysis\n" + ("District governance benchmarks and rural water utility operations are evaluated in this section. " * 16)
        for i in range(11, 26)
    ]
    rep2 = _make_pdf(
        tmp_path / "rural_water_report.pdf",
        p2_pages,
        toc=[[1, "_Ref81500522", 10], [1, "_Hlk82442261", 12], [1, "_bookmark13", 15]],
    )
    probe2, tags2, pred2 = _probe_and_classify(rep2)
    assert probe2["toc_preview"] == [], "Internal Word/InDesign bookmarks must be filtered from toc_preview"
    assert pred2["is_book"] is False
    assert pred2["shelf"] == "nonbook_noise"
    fused2 = tr.fuse_prism_triage(probe2, 0.78, "philosophy_mind", 2.0)
    assert fused2["is_book"] is False and fused2["shelf"] == "nonbook_noise"


def test_hardware_datasheet_rejected(tmp_path: Path):
    pages = [
        [
            (22.0, "QX9000 Series Datasheet"),
            (13.0, "Version 4.2 — Low-Power Wireless SoC"),
            (11.0, "QX9000-A: Not Recommended for New Designs (NRND)"),
        ],
        (
            "Product Overview\n"
            "The QX9000 is an integrated radio microcontroller. Refer to Ordering Information and Functional Block Diagram.\n"
            "Legal disclaimer notice: ALL DATA PROVIDED AS IS. IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED."
        ),
        "1. Pinout and Pin Layout\n" + ("GPIO0..GPIO31 pin mapping, VDD operating voltage 1.8V to 3.6V, supply current 12mA. " * 12),
        "2. Electrical Specifications\n" + ("Absolute Maximum Ratings, Recommended Operating Conditions, ambient temperature -40C to 85C, ESD ratings 2kV. " * 12),
    ] + [
        f"Section {i}. Electrical Characteristics\n" + ("Pin assignment table: VDD_IO 3.3V, ADC 12-bit, UART, SPI, I2C, PWM, surface-mount footprint tolerances. " * 14)
        for i in range(5, 22)
    ] + [
        "Revision History\nVersion 4.2 (2025-08): Updated Table 5 Absolute Maximum Ratings and Mechanical Specifications.\nVersion 4.1: Updated Package Information."
    ]
    ds = _make_pdf(
        tmp_path / "qx9000_datasheet.pdf",
        pages,
        toc=[
            [1, "Product Overview", 2],
            [1, "1. Pin Layout", 3],
            [1, "2. Electrical Specifications", 4],
            [1, "3. Mechanical Specifications", 12],
            [1, "Revision History", 22],
        ],
    )
    probe, tags, pred = _probe_and_classify(ds)
    assert pred["is_book"] is False
    assert pred["shelf"] == "nonbook_noise"
    assert tags["top_noise_cluster"] == "datasheet"
    fused = tr.fuse_prism_triage(probe, 0.74, "math_eng", 2.8)
    assert fused["is_book"] is False and fused["shelf"] == "nonbook_noise"


def test_technical_standard_specification_rejected(tmp_path: Path):
    pages = [
        (
            "Withdrawn Technical Series Publication\n"
            "Special Publication 400-12\n"
            "Cryptographic Transport Guidelines\n"
            "This publication is superseded by Special Publication 400-12 Rev 2."
        ),
        (
            "Authority\n"
            "Developed in accordance with statutory responsibilities for technical requirements for federal systems.\n"
            "Errata: Updated conformance requirements and normative references."
        ),
        "Table of Contents\n1. Purpose\n2. Definitions and Abbreviations\n3. Conformance Requirements\n4. Normative References",
        "1. Purpose\nThis section is informative. This technical specification defines interoperability requirements.",
    ] + [
        (
            f"Section {i}. Verifier Requirements\n"
            "When an authenticator is presented, the verifier SHALL validate the cryptographic nonce before granting access. "
            "The client SHALL NOT transmit plaintext secrets over unencrypted channels. "
            "Implementations MUST verify certificate chains and SHOULD enforce rate limiting on failed attempts. "
            "Additional telemetry MAY be recorded for audit trails. "
            + ("Conformance verification requires deterministic state transitions across protocol endpoints. " * 8)
        )
        for i in range(5, 24)
    ]
    spec = _make_pdf(
        tmp_path / "sp400_12.pdf",
        pages,
        toc=[[1, "1. Purpose", 4], [1, "2. Definitions and Abbreviations", 5], [1, "3. Conformance Requirements", 8]],
    )
    probe, tags, pred = _probe_and_classify(spec)
    assert pred["is_book"] is False
    assert pred["shelf"] == "nonbook_noise"
    assert tags["top_noise_cluster"] == "standards_spec"
    assert "normative_spec_prose" in tags["tags"]
    fused = tr.fuse_prism_triage(probe, 0.70, "cs_ml", 3.1)
    assert fused["is_book"] is False and fused["shelf"] == "nonbook_noise"


def test_shareholder_letter_rejected_and_bogus_printmgr_title_cleaned(tmp_path: Path):
    pages = [
        [(20.0, "Annual Letter from the Chairman"), (12.0, "A brief note honoring our long-serving board director and partner in capital allocation. " * 8)],
        (
            "APEX INDUSTRIAL CORP.\n"
            "To the Shareholders of Apex Industrial Corp.:\n"
            "Apex now has more than two million shareholder accounts. Each fiscal year I write this letter to explain our operating earnings, "
            "dividends, capital gains, and long-term balance sheet strength to our fellow shareholders. " * 4
        ),
    ] + [
        (
            "During the fiscal year our subsidiaries increased operating earnings and net earnings while avoiding excessive leverage. "
            "We deployed retained earnings into share repurchases whenever market value traded below intrinsic book value. "
            "Long-term shareholders benefit when management thinks like owners rather than quarterly traders. " * 4
        )
        for _ in range(3, 16)
    ] + [
        "Apex Industrial Corp. Performance vs. the S&P 500\nAnnual Percentage Change in Per-Share Market Value with Dividends Included\n2020  18.4  16.2\n2021  24.1  28.7\n2022  -4.2  -18.1\n2023  15.8  26.3"
    ]
    ltr = _make_pdf(
        tmp_path / "2025_letter.pdf",
        pages,
        metadata={"title": "printmgr file", "producer": "Acrobat Distiller"},
    )
    probe, tags, pred = _probe_and_classify(ltr)
    assert not tr.is_meaningful_meta_title("printmgr file")
    assert probe["title"] == "Annual Letter from the Chairman"
    assert pred["is_book"] is False
    assert pred["shelf"] == "nonbook_noise"
    assert "shareholder_letter" in tags["tags"]
    fused = tr.fuse_prism_triage(probe, 0.75, "philosophy_mind", 1.9)
    assert fused["is_book"] is False and fused["shelf"] == "nonbook_noise"


def test_negative_controls_books_about_hardware_reports_standards_and_policy_preserved(tmp_path: Path):
    # 1. Book ABOUT hardware & reading datasheets (with ISBN + chapters)
    hw_isbn_pages = [
        [(22.0, "Mastering Embedded Hardware Design"), (14.0, "By Clara Lindholm")],
        "Copyright 2024 by Northbridge Technical Press\nFirst Edition\nAll rights reserved.\nISBN 978-0-596-52068-7",
        "Table of Contents\nChapter 1: Reading a Component Datasheet\nChapter 2: Pinout and Electrical Characteristics\nChapter 3: Operating Voltage and Thermal Limits\nChapter 4: Board Layout",
    ] + [
        f"Chapter {i}: Embedded Design Practice\n"
        + (
            "Engineers learn how to read a hardware datasheet carefully, checking absolute maximum ratings, pinout tables, "
            "operating voltage ranges, supply current budgets, and electrical specifications before routing a printed circuit board. "
            * 10
        )
        for i in range(1, 20)
    ]
    hw_book = _make_pdf(
        tmp_path / "mastering_embedded_hardware.pdf",
        hw_isbn_pages,
        metadata={"title": "Mastering Embedded Hardware Design", "author": "Clara Lindholm"},
        toc=[[1, "Chapter 1: Reading a Component Datasheet", 4], [1, "Chapter 2: Pinout and Electrical Characteristics", 9]],
    )
    _, _, pred_hw = _probe_and_classify(hw_book)
    assert pred_hw["is_book"] is True, f"Book about hardware falsely rejected: {pred_hw}"

    # 2. Open-access book ABOUT hardware (NO ISBN, chapters + publisher)
    hw_open_pages = [
        [(22.0, "Practical Microcontroller Interfacing"), (14.0, "By Devendra Kulkarni")],
        "Published by Open Engineering Press\nFirst Edition\nAll rights reserved.",
        "Contents\nChapter 1: Digital Inputs\nChapter 2: Reading Pinout Diagrams\nChapter 3: Power Supplies\nChapter 4: Serial Buses",
    ] + [
        f"Chapter {i}: Interfacing Sensors\n"
        + (
            "In this chapter we examine how microcontrollers interface with sensors, explaining pinout conventions, "
            "operating voltage levels, and how engineers interpret electrical characteristics from component datasheets. "
            * 10
        )
        for i in range(1, 18)
    ]
    hw_open = _make_pdf(tmp_path / "practical_microcontroller_interfacing.pdf", hw_open_pages)
    _, _, pred_hw_open = _probe_and_classify(hw_open)
    assert pred_hw_open["is_book"] is True, f"Open-access book about hardware falsely rejected: {pred_hw_open}"

    # 3. Book ABOUT annual reports & shareholder letters (with ISBN + chapters, even quoting a salutation inside body!)
    ar_pages = [
        [(22.0, "How to Read Annual Reports and Shareholder Letters"), (14.0, "By Samuel Osei")],
        "Copyright 2023 by Meridian University Press\nSecond Edition\nAll rights reserved.\nISBN 978-0-262-04411-9",
        "Table of Contents\nChapter 1: Financial Statements\nChapter 2: Decoding Shareholder Letters\nChapter 3: Capital Allocation\nChapter 4: Valuation",
    ] + [
        f"Chapter {i}: Studying Corporate Disclosures\n"
        + (
            "Value investors study annual reports, Form 10-K risk factors, balance sheets, dividends, operating earnings, "
            "and capital gains across decades. A classic letter might open with 'Dear Shareholders,' before discussing per-share book value. "
            * 10
        )
        for i in range(1, 20)
    ]
    ar_book = _make_pdf(
        tmp_path / "reading_annual_reports.pdf",
        ar_pages,
        metadata={"title": "How to Read Annual Reports and Shareholder Letters", "author": "Samuel Osei"},
        toc=[[1, "Chapter 1: Financial Statements", 4], [1, "Chapter 2: Decoding Shareholder Letters", 9]],
    )
    _, _, pred_ar = _probe_and_classify(ar_book)
    assert pred_ar["is_book"] is True, f"Book about annual reports falsely rejected: {pred_ar}"

    # 4. Book ABOUT technical standards & security protocols (with ISBN + chapters)
    std_pages = [
        [(22.0, "Applied Network Security Protocols"), (14.0, "By Hannah Bergstrom")],
        "Copyright 2024 by Cambridge Technical Press\nISBN 978-1-108-49201-0\nAll rights reserved.",
        "Contents\nChapter 1: Transport Security\nChapter 2: Standards and Interoperability\nChapter 3: Authentication\nChapter 4: Threat Models",
    ] + [
        f"Chapter {i}: Protocol Architecture\n"
        + (
            "Security standards rely on normative references and careful conformance testing. "
            "For example, RFC specifications state that a server MUST authenticate the peer before resuming a session. "
            "Understanding why protocol designers chose these trade-offs helps engineers build resilient systems. "
            * 9
        )
        for i in range(1, 18)
    ]
    std_book = _make_pdf(tmp_path / "applied_network_security.pdf", std_pages)
    _, _, pred_std = _probe_and_classify(std_book)
    assert pred_std["is_book"] is True, f"Book about security standards falsely rejected: {pred_std}"

    # 5. Book ABOUT public policy & national strategy (with ISBN + chapters)
    pol_pages = [
        [(22.0, "Public Health Policy and National Strategy"), (14.0, "By Meera Krishnan")],
        "Copyright 2024 by Oxford University Press\nFirst Edition\nISBN 978-0-19-884210-1\nAll rights reserved.",
        "Contents\nChapter 1: Origins of Public Insurance\nChapter 2: Policy Design\nChapter 3: Institutional Capacity\nChapter 4: Reforms",
    ] + [
        f"Chapter {i}: Comparative Policy History\n"
        + (
            "Historians of public health trace how an advisory committee or working group drafts policy recommendations "
            "and an executive summary for parliament before lasting institutional reforms take root across provinces. "
            * 10
        )
        for i in range(1, 18)
    ]
    pol_book = _make_pdf(tmp_path / "public_health_policy_book.pdf", pol_pages)
    _, _, pred_pol = _probe_and_classify(pol_book)
    assert pred_pol["is_book"] is True, f"Book about public policy falsely rejected: {pred_pol}"

    # 6. Zero-text portrait scanned book preserves full scan recall
    scan_doc = fitz.open()
    for _ in range(18):
        scan_doc.new_page(width=595, height=842)
    scan_path = tmp_path / "scanned_monograph.pdf"
    scan_doc.save(scan_path)
    scan_doc.close()
    scan_probe, _, scan_pred = _probe_and_classify(scan_path)
    assert scan_probe["needs_ocr"] is True
    assert scan_pred["is_book"] is True
    fused_scan = tr.fuse_prism_triage(scan_probe, 0.20, "nonbook_noise", 1.5)
    assert fused_scan["is_book"] is True


def test_shelf_disambiguation_and_title_flyleaf_hygiene(tmp_path: Path):
    # 1. Discrete Mathematics book -> math_eng (not cs_ml despite "Atomic and Molecular Statements")
    dm_pages = [
        [(22.0, "Discrete Mathematics"), (14.0, "An Open Introduction"), (12.0, "By Oscar Levin")],
        "Copyright 2021\nISBN 978-1-79290-169-0\nThird Edition",
        "Contents\nChapter 1: Counting\nChapter 2: Sequences and Recurrence Relations\nChapter 3: Symbolic Logic",
    ] + [
        f"Chapter {i}: Combinatorics and Proofs\n"
        + ("Mathematical statements, atomic and molecular statements, recurrence relations, binomial coefficients, and induction proofs. " * 10)
        for i in range(1, 16)
    ]
    dm = _make_pdf(
        tmp_path / "discrete_math.pdf",
        dm_pages,
        toc=[[1, "Chapter 1: Counting", 4], [2, "Atomic and Molecular Statements", 6], [1, "Chapter 2: Recurrence Relations", 10]],
    )
    _, _, pred_dm = _probe_and_classify(dm)
    assert pred_dm["is_book"] is True and pred_dm["shelf"] == "math_eng"

    # 2. Contemplative / Ethical philosophy book -> philosophy_mind
    ph_pages = [
        [(22.0, "Paths of Virtue and Yoga"), (14.0, "Lectures on Duty and Action")],
        "Second Edition\nPublished by Heritage Press",
    ] + [
        f"Chapter {i}: Unselfish Duty\n"
        + ("True virtue arises from selfless action, detachment from results, contemplation, and steady awareness of dharma in daily work. " * 10)
        for i in range(1, 16)
    ]
    ph = _make_pdf(tmp_path / "paths_of_virtue_yoga.pdf", ph_pages)
    _, _, pred_ph = _probe_and_classify(ph)
    assert pred_ph["is_book"] is True and pred_ph["shelf"] == "philosophy_mind"

    # 3. Dialogue-rich literary novel mentioning "philosophy" once -> fiction_narrative
    fic_pages = [
        [(22.0, "The Lanterns in Autumn"), (14.0, "By Ananya Sen")],
        "First Edition\nPublished by Lotus Literary Press",
    ] + [
        f"Chapter {i}\n"
        + (
            "'You always speak of philosophy when the rain arrives,' she objected softly. "
            "'Only because silence asks questions,' he replied, and smiled across the lamp-lit veranda. "
            "She whispered back, laughed once, and sighed as the distant ferry bell rang down the river. "
            "He asked whether she remembered the old river house, and she answered without turning. "
            * 6
        )
        for i in range(1, 16)
    ]
    fic = _make_pdf(tmp_path / "lanterns_autumn.pdf", fic_pages)
    _, _, pred_fic = _probe_and_classify(fic)
    assert pred_fic["is_book"] is True and pred_fic["shelf"] == "fiction_narrative"

    # 4. Publisher promo flyleaf on p.1 + Contents on p.2 must NOT hijack title extraction
    promo_pages = [
        [
            (13.0, "Digital Classics Library"),
            (13.0, "https://classics.example.org/"),
            (19.5, "Get even more from Digital Classics"),
            (13.0, "You can get your own copy of this text to keep. Purchase a full copy for notes and illustrations."),
            (15.0, "Buy a copy"),
        ],
        [(16.0, "Contents"), (14.0, "Act 1"), (14.0, "Act 2"), (14.0, "Act 3")],
        [(22.0, "The Tempest"), (14.0, "By William Shakespeare")],
    ] + [
        f"ACT {i}\nScene 1\n" + ("Enter PROSPERO and MIRANDA upon the island shore as thunder rolls across the bay. " * 14)
        for i in range(1, 15)
    ]
    promo = _make_pdf(tmp_path / "tempest_edition.pdf", promo_pages)
    promo_probe, _, promo_pred = _probe_and_classify(promo)
    assert promo_pred["is_book"] is True
    assert promo_probe["title"] == "The Tempest"

    # 5. Slide deck opening with "Announcements" on slide 1 extracts real title from slide 2
    slide_pages = [
        [(44.0, "Announcements"), (18.0, "Homework 1 due Tuesday at 11:59pm"), (18.0, "Project 1 released this week")],
        [(44.0, "CS 401: Distributed Consensus"), (24.0, "Instructors: Prof. A. Rao")],
    ] + [
        [(36.0, f"Slide {i}: Replication"), (20.0, "• Leader election\n• Log consistency\n• Quorum intersection")]
        for i in range(3, 18)
    ]
    deck = _make_pdf(
        tmp_path / "cs401_lec02.pdf",
        slide_pages,
        metadata={"creator": "Microsoft PowerPoint"},
        landscape=True,
    )
    deck_probe, _, deck_pred = _probe_and_classify(deck)
    assert deck_pred["is_book"] is False and deck_pred["shelf"] == "nonbook_noise"
    assert deck_probe["title"] == "CS 401: Distributed Consensus"
