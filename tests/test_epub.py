"""Comprehensive tests for EPUB 2/3 support, security bounds, PDF proxy caching, and mixed shelf workflows."""
from __future__ import annotations

import asyncio
import io
import socket
import sys
import zipfile
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod
import epub_reader as er
import library as lib_mod


def _make_png_bytes(color: tuple[int, int, int] = (36, 94, 158), size: tuple[int, int] = (240, 340)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    im.save(buf, format="PNG")
    return buf.getvalue()


def _build_synthetic_epub3(
    *,
    title: str = "Distributed Consensus in Practice",
    author: str = "Leslie Lamport",
    isbn: str = "9780134685991",
    include_cover: bool = True,
    include_inline_image: bool = True,
    paragraphs_per_chapter: int = 18,
    extra_html_injection: str = "",
    extra_members: dict[str, bytes] | None = None,
) -> bytes:
    """Build a reproducible multi-chapter EPUB3 with non-alphabetical spine order, nested NAV TOC, cover, and image."""
    cover_png = _make_png_bytes((28, 72, 132), (300, 440))
    diagram_png = _make_png_bytes((180, 92, 44), (220, 140))

    p_ch1 = (
        "Replicated state machines execute deterministic commands in identical sequence across fault-tolerant nodes "
        "so quorum intersections preserve safety during network partitions. "
    ) * paragraphs_per_chapter
    p_ch1_sub = (
        "Leader leases require bounded clock drift assumptions whereas quorum reads trade one extra round-trip "
        "for strict linearizability under asymmetric packet loss. "
    ) * paragraphs_per_chapter
    p_ch2 = (
        "Backpressure and bounded queues prevent cascading retry storms when downstream storage latency spikes "
        "beyond the caller timeout budget. "
    ) * paragraphs_per_chapter

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )

        cover_manifest = (
            '<item id="cov-img" href="images/cover.png" media-type="image/png" properties="cover-image"/>'
            if include_cover
            else ""
        )
        fig_manifest = (
            '<item id="fig-quorum" href="images/quorum.png" media-type="image/png"/>'
            if include_inline_image
            else ""
        )
        # Deliberately list z_second before a_first in manifest while spine orders a_first then z_second!
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="pub-id" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="pub-id">urn:isbn:{isbn}</dc:identifier>
    <dc:title id="t1">{title}</dc:title>
    <meta refines="#t1" property="title-type">main</meta>
    <dc:creator id="c1">{author}</dc:creator>
    <meta refines="#c1" property="role" scheme="marc:relators">aut</meta>
    <dc:language>en</dc:language>
    <dc:subject>Distributed Systems</dc:subject>
    <dc:subject>Computer Science</dc:subject>
    <dc:publisher>Folio Technical Press</dc:publisher>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="css" href="styles/book.css" media-type="text/css"/>
    {cover_manifest}
    {fig_manifest}
    <item id="z_second" href="text/zz_backpressure.xhtml" media-type="application/xhtml+xml"/>
    <item id="a_first" href="text/aa_quorums.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="a_first"/>
    <itemref idref="z_second"/>
  </spine>
</package>""",
        )

        zf.writestr(
            "OEBPS/styles/book.css",
            "body { font-family: serif; line-height: 1.45; } h1, h2 { margin-top: 1em; }",
        )
        zf.writestr(
            "OEBPS/nav.xhtml",
            """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>Contents</title></head>
<body>
  <nav epub:type="toc">
    <h1>Table of Contents</h1>
    <ol>
      <li>
        <a href="text/aa_quorums.xhtml">Chapter 1: Quorum Intersection</a>
        <ol>
          <li><a href="text/aa_quorums.xhtml#leases">Leader Leases and Linearizability</a></li>
        </ol>
      </li>
      <li><a href="text/zz_backpressure.xhtml">Chapter 2: Bounded Queues &amp; Backpressure</a></li>
    </ol>
  </nav>
</body>
</html>""",
        )

        if include_cover:
            zf.writestr("OEBPS/images/cover.png", cover_png)
        if include_inline_image:
            zf.writestr("OEBPS/images/quorum.png", diagram_png)

        fig_tag = '<p><img src="../images/quorum.png" alt="Quorum Diagram"/></p>' if include_inline_image else ""
        zf.writestr(
            "OEBPS/text/aa_quorums.xhtml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Chapter 1</title><link rel="stylesheet" type="text/css" href="../styles/book.css"/></head>
<body>
  <h1>Chapter 1: Quorum Intersection</h1>
  {fig_tag}
  <p>{p_ch1}</p>
  <h2 id="leases">Leader Leases and Linearizability</h2>
  <p>{p_ch1_sub}</p>
  {extra_html_injection}
</body>
</html>""",
        )
        zf.writestr(
            "OEBPS/text/zz_backpressure.xhtml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Chapter 2</title><link rel="stylesheet" type="text/css" href="../styles/book.css"/></head>
<body>
  <h1>Chapter 2: Bounded Queues &amp; Backpressure</h1>
  <p>{p_ch2}</p>
</body>
</html>""",
        )
        for k, v in (extra_members or {}).items():
            zf.writestr(k, v)

    return buf.getvalue()


def _build_synthetic_epub2_ncx(*, bare_roman_numerals: bool = True) -> bytes:
    """Build an EPUB2 package with NCX navigation and <meta name='cover'/>."""
    cover_png = _make_png_bytes((92, 46, 114), (240, 360))
    ch1_label = "I" if bare_roman_numerals else "Chapter 1: The Harbor"
    ch2_label = "II" if bare_roman_numerals else "Chapter 2: The Lantern"
    prose1 = ("The harbor bell echoed across the quiet winter tide as fishermen mended their nets at dawn. " * 20)
    prose2 = ("At dusk the lighthouse keeper lit the brass lantern and watched distant sails cross the cape. " * 20)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OPS/package.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>""",
        )
        zf.writestr(
            "OPS/package.opf",
            """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>Winter Harbor</dc:title>
    <dc:creator opf:role="aut">Clara Vance</dc:creator>
    <dc:identifier id="BookId">urn:uuid:winter-harbor-001</dc:identifier>
    <dc:subject>Fiction</dc:subject>
    <meta name="cover" content="cover-image-item"/>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="cover-image-item" href="img/cover.png" media-type="image/png"/>
    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>""",
        )
        zf.writestr(
            "OPS/toc.ncx",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>
    <navPoint id="n0" playOrder="1">
      <navLabel><text>Winter Harbor</text></navLabel>
      <content src="ch1.xhtml"/>
    </navPoint>
    <navPoint id="n1" playOrder="2">
      <navLabel><text>{ch1_label}</text></navLabel>
      <content src="ch1.xhtml"/>
    </navPoint>
    <navPoint id="n2" playOrder="3">
      <navLabel><text>{ch2_label}</text></navLabel>
      <content src="ch2.xhtml"/>
    </navPoint>
  </navMap>
</ncx>""",
        )
        zf.writestr("OPS/img/cover.png", cover_png)
        zf.writestr("OPS/ch1.xhtml", f"<html xmlns='http://www.w3.org/1999/xhtml'><body><h1>Chapter I</h1><p>{prose1}</p></body></html>")
        zf.writestr("OPS/ch2.xhtml", f"<html xmlns='http://www.w3.org/1999/xhtml'><body><h1>Chapter II</h1><p>{prose2}</p></body></html>")
    return buf.getvalue()


def _make_simple_pdf(pages: int, title: str = "Sample PDF Book") -> bytes:
    with fitz.open() as doc:
        for i in range(pages):
            pg = doc.new_page(width=420, height=595)
            pg.insert_text(
                (48, 72),
                f"Chapter {i + 1}: Probability Foundations\n\n"
                + ("Conditional expectation projects random variables onto sigma-algebras in L2 space. " * 10),
                fontsize=11,
            )
        doc.set_metadata({"title": title, "author": "Andrey Kolmogorov"})
        if pages >= 2:
            doc.set_toc([[1, f"Chapter {i + 1}", i + 1] for i in range(min(3, pages))])
        return doc.tobytes(deflate=True)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[lib_mod.LibraryStore, TestClient]:
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("FOLIO_PUBLIC_MODE", raising=False)
    store = lib_mod.LibraryStore(data_dir=tmp_path / "folio_data", memory_dir=tmp_path / "ReadingMemory")
    monkeypatch.setattr(app_mod, "_store", store)
    return store, TestClient(app_mod.app)


def test_epub3_folder_scan_preserves_source_dir_identity_spine_order_images_toc_and_downstream_features(
    tmp_path: Path, isolated_env: tuple[lib_mod.LibraryStore, TestClient]
):
    store, client = isolated_env
    books_dir = tmp_path / "user_books"
    books_dir.mkdir()
    epub_path = books_dir / "consensus_guide.epub"
    epub_path.write_bytes(_build_synthetic_epub3())

    before_snapshot = sorted(p.name for p in books_dir.iterdir())
    stats = asyncio.run(store.scan_folders([books_dir]))
    after_snapshot = sorted(p.name for p in books_dir.iterdir())

    # 1. Source folder untouched & stable identity from original .epub path
    assert before_snapshot == after_snapshot == ["consensus_guide.epub"]
    assert stats["books_found"] == 1
    expected_id = lib_mod._short_id(epub_path)

    state = store.get_library_state()
    assert len(state["books"]) == 1
    shelf_entry = state["books"][0]
    assert shelf_entry["id"] == expected_id
    assert shelf_entry["filename"] == "consensus_guide.epub"
    assert shelf_entry["filename"].endswith(".epub")
    assert shelf_entry["title"] == "Distributed Consensus in Practice"
    assert shelf_entry["author"] == "Leslie Lamport"

    book = store.get_book(expected_id)
    assert book is not None
    assert book["filename"] == "consensus_guide.epub"
    assert Path(book["path"]).parent == (store.data_dir / "epub_proxies").resolve()
    assert Path(book["path"]).is_file()

    # 2. Spine order, embedded text, embedded images, cover, and restored hierarchical TOC in proxy PDF
    with fitz.open(book["path"]) as proxy_doc:
        toc = proxy_doc.get_toc()
        assert len(toc) >= 3
        assert toc[0][0] == 1 and "Chapter 1: Quorum Intersection" in toc[0][1]
        assert toc[1][0] == 2 and "Leader Leases" in toc[1][1]
        assert any("Chapter 2: Bounded Queues" in item[1] for item in toc)
        ch1_page = toc[0][2]
        ch2_page = next(item[2] for item in toc if "Chapter 2" in item[1])
        assert 1 < ch1_page < ch2_page  # Page 1 is OPF cover; aa_quorums precedes zz_backpressure per spine
        assert sum(len(pg.get_images()) for pg in proxy_doc) >= 2  # Cover + inline diagram
        assert proxy_doc.metadata["title"] == "Distributed Consensus in Practice"
        assert proxy_doc.metadata["author"] == "Leslie Lamport"

    chapters = book["chapters"]
    assert len(chapters) == 2
    assert chapters[0]["title"] == "Chapter 1: Quorum Intersection"
    assert chapters[1]["title"] == "Chapter 2: Bounded Queues & Backpressure"
    assert chapters[0]["start_page"] < chapters[1]["start_page"]

    # 3. Cover, page PNG, spatial blocks, bookmark, clean text, reflow anchors, recap, vocab, search, and recall
    assert client.get(book["cover_url"]).status_code == 200
    ch1 = chapters[0]
    pg_resp = client.get(f"/api/books/{expected_id}/page/{ch1['start_page']}")
    assert pg_resp.status_code == 200 and pg_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    blocks_res = asyncio.run(store.get_page_blocks(ch1["id"], ch1["start_page"]))
    assert len(blocks_res["blocks"]) >= 1
    b0 = blocks_res["blocks"][0]
    assert 0.0 <= b0["x"] <= 100.0 and b0["w"] > 5.0

    # Bookmark & progress persist across rescan and reuse cached PDF proxy
    proxy_mtime_before = Path(book["path"]).stat().st_mtime_ns
    store.bookmark(ch1["id"], ch1["start_page"], 0)
    store.save_chapter_progress(ch1["id"], ch1["end_page"])

    asyncio.run(store.scan_folders([books_dir], clear_existing=True))
    assert Path(book["path"]).stat().st_mtime_ns == proxy_mtime_before
    after_rescan = store.get_book(expected_id)
    assert after_rescan is not None
    assert after_rescan["chapters"][0]["last_read_page"] == ch1["end_page"]
    assert store.get_library_state()["books"][0]["bookmark"]["page"] == ch1["start_page"]

    # Clean text, reflow ### Page N anchors, recap, and recall quote grounding
    clean_text = asyncio.run(store.get_page_clean_text(ch1["id"], ch1["start_page"]))
    assert "Replicated state machines" in clean_text
    reflow = asyncio.run(store.get_chapter_reflow(ch1["id"]))
    assert f"### Page {ch1['start_page']}" in reflow["markdown"]

    recap = asyncio.run(store.get_previously_on(chapters[1]["id"]))
    assert len(recap["bullets"]) >= 1

    rec = asyncio.run(store.recommend_chapters("bounded queues and cascading retry storms"))
    assert rec["picks"] and rec["picks"][0]["id"] == chapters[1]["id"]

    ev = asyncio.run(
        store.evaluate_recall(
            ch1["id"],
            "Replicated state machines run commands in the same order across quorums while leader leases rely on bounded clock drift.",
        )
    )
    assert ev["depth_score"] > 0.5
    assert Path(ev["md_path"]).is_file()


def test_epub2_ncx_bare_roman_numerals_and_spine_only_fallback(
    tmp_path: Path, isolated_env: tuple[lib_mod.LibraryStore, TestClient]
):
    store, _ = isolated_env

    # 1. EPUB2 with toc.ncx and bare Roman numeral chapter labels ("I", "II")
    epub2_bytes = _build_synthetic_epub2_ncx(bare_roman_numerals=True)
    up2 = asyncio.run(store.ingest_uploaded_pdf("winter_harbor.epub", epub2_bytes))
    b2 = up2["book"]
    assert b2["filename"] == "winter_harbor.epub"
    assert b2["title"] == "Winter Harbor"
    assert b2["author"] == "Clara Vance"
    assert [c["title"] for c in b2["chapters"]] == ["Chapter I", "Chapter II"]

    # 2. Spine-only EPUB without toc.ncx or nav.xhtml synthesizes chapters from spine XHTML headings
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
            <rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>""",
        )
        zf.writestr(
            "content.opf",
            """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">spine-only-1</dc:identifier>
    <dc:title>Spine Only Essays</dc:title>
    <dc:creator>Michel de Montaigne</dc:creator>
  </metadata>
  <manifest>
    <item id="e1" href="essay1.xhtml" media-type="application/xhtml+xml"/>
    <item id="e2" href="essay2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="e1"/>
    <itemref idref="e2"/>
  </spine>
</package>""",
        )
        zf.writestr(
            "essay1.xhtml",
            "<html xmlns='http://www.w3.org/1999/xhtml'><body><h1>On Solitude and Reflection</h1><p>"
            + ("True solitude resides in detachment of judgment rather than mere physical distance from crowds. " * 20)
            + "</p></body></html>",
        )
        zf.writestr(
            "essay2.xhtml",
            "<html xmlns='http://www.w3.org/1999/xhtml'><body><h1>On Experience and Habit</h1><p>"
            + ("Experience instructs us carefully when we attend closely to our own daily errors. " * 20)
            + "</p></body></html>",
        )
    up_spine = asyncio.run(store.ingest_uploaded_pdf("montaigne.epub", buf.getvalue()))
    assert [c["title"] for c in up_spine["book"]["chapters"]] == [
        "On Solitude and Reflection",
        "On Experience and Habit",
    ]


def test_mixed_local_folders_uploads_duplicate_bytes_and_lower_epub_min_pages(
    tmp_path: Path, isolated_env: tuple[lib_mod.LibraryStore, TestClient]
):
    store, client = isolated_env
    folder = tmp_path / "mixed_library"
    folder.mkdir()

    # Short 2-page EPUB (below PDF's 4-page & 12-page floor) + exact-byte duplicate EPUB + valid 6-page PDF + 2-page PDF
    short_epub = _build_synthetic_epub3(
        title="Two Page Novella",
        author="Anton Chekhov",
        include_cover=False,
        include_inline_image=False,
        paragraphs_per_chapter=2,
    )
    (folder / "chekhov_short.epub").write_bytes(short_epub)
    (folder / "chekhov_short_copy.epub").write_bytes(short_epub)
    (folder / "kolmogorov_prob.pdf").write_bytes(_make_simple_pdf(6, title="Foundations of Probability"))
    (folder / "too_short.pdf").write_bytes(_make_simple_pdf(2, title="Two Page Flyer"))
    # Pad candidate count > 15 to exercise scan_folders min_pages filtering
    for idx in range(15):
        (folder / f"flyer_{idx:02d}.pdf").write_bytes(_make_simple_pdf(2, title=f"Flyer {idx}"))

    stats = asyncio.run(store.scan_folders([folder], min_pages=12))
    state = store.get_library_state()
    book_fns = {b["filename"] for b in state["books"]}
    dup_fns = {d["filename"] for d in state["duplicates"]}

    # Short 2-page EPUB passes lower EPUB min_pages while 2-page PDFs are excluded; duplicate EPUB bytes caught!
    assert ("chekhov_short.epub" in book_fns) ^ ("chekhov_short_copy.epub" in book_fns)
    assert ("chekhov_short.epub" in dup_fns) ^ ("chekhov_short_copy.epub" in dup_fns)
    assert "too_short.pdf" not in book_fns
    assert stats["duplicates"] == 1

    # Browser multipart upload of a 2-page PDF fails (<4 pages), whereas a short EPUB succeeds!
    r_short_pdf = client.post(
        "/api/upload",
        files={"file": ("tiny.pdf", _make_simple_pdf(2), "application/pdf")},
    )
    assert r_short_pdf.status_code == 400

    uploaded_epub_bytes = _build_synthetic_epub2_ncx(bare_roman_numerals=False)
    r_epub = client.post(
        "/api/upload",
        files={"file": ("harbor_edition.epub", uploaded_epub_bytes, "application/epub+zip")},
    )
    assert r_epub.status_code == 200
    up_book = r_epub.json()["book"]
    assert up_book["filename"] == "harbor_edition.epub"
    assert up_book["pages"] < 12

    # Finish chapter 1 on uploaded EPUB, then re-upload same bytes with different filename -> duplicate detected & progress kept!
    client.post(f"/api/chapters/{up_book['chapters'][0]['id']}/finish")
    r_repeat = client.post(
        "/api/upload",
        files={"file": ("harbor_renamed.epub", uploaded_epub_bytes, "application/epub+zip")},
    )
    assert r_repeat.status_code == 200
    assert r_repeat.json()["mode"] == "duplicate"
    assert r_repeat.json()["book"]["id"] == up_book["id"]
    assert r_repeat.json()["book"]["completed_chapters"] == 1

    # Uploading exact same bytes as an already-indexed folder EPUB also detects duplicate!
    r_cross_dup = client.post(
        "/api/upload",
        files={"file": ("chekhov_browser_copy.epub", short_epub, "application/epub+zip")},
    )
    assert r_cross_dup.status_code == 200
    assert r_cross_dup.json()["mode"] == "duplicate"

    # Mixed shelf holds both local-folder books and browser-uploaded EPUBs/PDFs together
    r_pdf_up = client.post(
        "/api/upload",
        files={"file": ("uploaded_prob.pdf", _make_simple_pdf(5, title="Measure Theory Notes"), "application/pdf")},
    )
    assert r_pdf_up.status_code == 200
    final_state = store.get_library_state()
    final_fns = {b["filename"] for b in final_state["books"]}
    assert "harbor_edition.epub" in final_fns
    assert "uploaded_prob.pdf" in final_fns
    assert any(fn.startswith("chekhov_short") and fn.endswith(".epub") for fn in final_fns)


def test_rejects_encrypted_drm_malformed_and_unsafe_epubs_with_clear_errors(
    tmp_path: Path, isolated_env: tuple[lib_mod.LibraryStore, TestClient]
):
    store, client = isolated_env

    # 1. Corrupt non-ZIP bytes uploaded as .epub
    r_bad = client.post("/api/upload", files={"file": ("broken.epub", b"not-a-zip-archive", "application/epub+zip")})
    assert r_bad.status_code == 400
    assert "malformed" in r_bad.json()["detail"].lower() or "valid" in r_bad.json()["detail"].lower()

    # 2. ZIP missing META-INF/container.xml
    buf_no_container = io.BytesIO()
    with zipfile.ZipFile(buf_no_container, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip")
        zf.writestr("hello.txt", b"hello")
    r_nc = client.post("/api/upload", files={"file": ("nocontainer.epub", buf_no_container.getvalue(), "application/epub+zip")})
    assert r_nc.status_code == 400
    assert "container.xml" in r_nc.json()["detail"].lower()

    # 3. DRM content-encrypted EPUB (META-INF/encryption.xml encrypting chapter XHTML)
    drm_epub = _build_synthetic_epub3(
        extra_members={
            "META-INF/encryption.xml": b"""<?xml version="1.0" encoding="UTF-8"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/text/aa_quorums.xhtml"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>"""
        }
    )
    r_drm = client.post("/api/upload", files={"file": ("drm_locked.epub", drm_epub, "application/epub+zip")})
    assert r_drm.status_code == 400
    assert "encrypted" in r_drm.json()["detail"].lower() or "drm" in r_drm.json()["detail"].lower()

    # 4. Benign IDPF font-only obfuscation in encryption.xml IS allowed cleanly
    font_obf_epub = _build_synthetic_epub3(
        extra_members={
            "OEBPS/fonts/body.otf": b"\x00\x01\x02\x03obfuscatedfontbytes",
            "META-INF/encryption.xml": b"""<?xml version="1.0" encoding="UTF-8"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/body.otf"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>""",
        }
    )
    r_font_ok = client.post("/api/upload", files={"file": ("indesign_font_obf.epub", font_obf_epub, "application/epub+zip")})
    assert r_font_ok.status_code == 200
    assert r_font_ok.json()["book"]["filename"] == "indesign_font_obf.epub"

    # 5. Encrypted ZIP flag bit on member
    enc_zip_buf = io.BytesIO(_build_synthetic_epub2_ncx())
    raw_zip = bytearray(enc_zip_buf.getvalue())
    # Set general purpose bit 0 (encrypted) in first local file header (offset 6) & central directory
    raw_zip[6] |= 0x01
    cd_idx = raw_zip.find(b"PK\x01\x02")
    if cd_idx != -1:
        raw_zip[cd_idx + 8] |= 0x01
    r_enc_zip = client.post("/api/upload", files={"file": ("zip_encrypted.epub", bytes(raw_zip), "application/epub+zip")})
    assert r_enc_zip.status_code == 400
    assert "encrypted" in r_enc_zip.json()["detail"].lower()

    # 6. Path traversal entry
    trav_buf = io.BytesIO()
    with zipfile.ZipFile(trav_buf, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip")
        zf.writestr("../../outside.xhtml", b"<html><body>escape</body></html>")
    with pytest.raises(er.EpubSecurityError):
        er.build_epub_pdf_proxy(trav_buf.getvalue(), proxy_pdf_path=tmp_path / "nope.pdf")

    # 7. Archive member count bomb
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w") as zf:
        for i in range(er.MAX_ARCHIVE_MEMBERS + 5):
            zf.writestr(f"OEBPS/f_{i}.txt", b"x")
    with pytest.raises(er.EpubSecurityError, match="too many entries"):
        er.build_epub_pdf_proxy(many_buf.getvalue(), proxy_pdf_path=tmp_path / "many.pdf")

    # 8. High-ratio decompression zip bomb (> 1 MB at > 120x expansion)
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("OEBPS/bomb.xhtml", b"A" * (2 * 1024 * 1024))
    with pytest.raises(er.EpubSecurityError, match="expansion ratio"):
        er.build_epub_pdf_proxy(bomb_buf.getvalue(), proxy_pdf_path=tmp_path / "bomb.pdf")

    # 9. XML Billion-Laughs ENTITY bomb
    xxe_buf = io.BytesIO()
    with zipfile.ZipFile(xxe_buf, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            b"""<?xml version="1.0"?>
<!DOCTYPE lolz [ <!ENTITY lol "lol"> <!ENTITY lol2 "&lol;&lol;"> ]>
<container version="1.0"><rootfiles><rootfile full-path="content.opf"/></rootfiles></container>""",
        )
    with pytest.raises(er.EpubSecurityError, match="ENTITY"):
        er.build_epub_pdf_proxy(xxe_buf.getvalue(), proxy_pdf_path=tmp_path / "xxe.pdf")

    # Folder scan skips malformed/DRM EPUBs gracefully without crashing
    bad_folder = tmp_path / "bad_folder"
    bad_folder.mkdir()
    (bad_folder / "drm.epub").write_bytes(drm_epub)
    (bad_folder / "corrupt.epub").write_bytes(b"corrupt")
    (bad_folder / "good.epub").write_bytes(_build_synthetic_epub2_ncx())
    scan_res = asyncio.run(store.scan_folders([bad_folder], clear_existing=True))
    assert scan_res["books_found"] == 1


def test_sanitizes_embedded_scripts_and_blocks_external_resource_fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    hostile_injection = """
    <script type="text/javascript">window.__pwned = "SCRIPT_PAYLOAD_SHOULD_VANISH";</script>
    <iframe src="https://127.0.0.1:9/frame.html">IFRAME_SHOULD_VANISH</iframe>
    <link rel="stylesheet" href="https://127.0.0.1:9/remote.css"/>
    <style>@import url("https://127.0.0.1:9/import.css"); body { background: url("file:///etc/passwd"); }</style>
    <p onclick="evilClick()"><img src="https://127.0.0.1:9/tracker.png" alt="tracker"/>
    Safe prose before <a href="https://example.org/out">preserved anchor label</a> and after.</p>
    """
    hostile_epub = _build_synthetic_epub3(
        extra_html_injection=hostile_injection,
        extra_members={"OEBPS/scripts/payload.js": b"fetch('https://127.0.0.1:9/exfil')"},
    )

    def _forbid_network(*args, **kwargs):
        raise AssertionError("Network access attempted during EPUB conversion!")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    proxy_pdf = tmp_path / "sanitized.pdf"
    res = er.build_epub_pdf_proxy(hostile_epub, proxy_pdf_path=proxy_pdf)
    assert res.pages >= 2

    with fitz.open(proxy_pdf) as doc:
        full_text = "\n".join(pg.get_text("text") for pg in doc)
        assert "SCRIPT_PAYLOAD_SHOULD_VANISH" not in full_text
        assert "IFRAME_SHOULD_VANISH" not in full_text
        assert "preserved anchor label" in full_text
        for pg in doc:
            for lnk in pg.get_links():
                assert lnk.get("kind") == fitz.LINK_GOTO
                assert "uri" not in lnk


@pytest.mark.skipif(
    not Path("/tmp/folio_epub_test/alice_epub3.epub").is_file(),
    reason="Optional /tmp public-domain EPUBs not cached locally",
)
def test_real_public_domain_epubs_in_tmp(tmp_path: Path, isolated_env: tuple[lib_mod.LibraryStore, TestClient]):
    store, _ = isolated_env
    tmp_epub_dir = Path("/tmp/folio_epub_test")
    before = sorted(p.name for p in tmp_epub_dir.iterdir())
    stats = asyncio.run(store.scan_folders([tmp_epub_dir]))
    after = sorted(p.name for p in tmp_epub_dir.iterdir())

    assert before == after
    assert stats["books_found"] >= 2
    books = {b["filename"]: store.get_book(b["id"]) for b in store.get_library_state()["books"]}
    assert "alice_epub3.epub" in books
    alice = books["alice_epub3.epub"]
    assert alice is not None
    assert "Alice" in alice["title"]
    assert alice["author"] == "Lewis Carroll"
    assert len(alice["chapters"]) >= 10
    assert "Down the Rabbit-Hole" in alice["chapters"][0]["title"]
