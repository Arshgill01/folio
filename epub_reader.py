"""Secure, zero-extra-dependency EPUB 2/3 reader & deterministic PDF proxy builder for Folio.

Validates untrusted EPUB archives (bounding member counts, uncompressed byte budgets,
expansion ratios, path traversal, XML entity bombs, and DRM/encryption), sanitizes out
embedded scripts and external/non-archive resources, lays out spine chapters in reading
order via PyMuPDF, and produces a stable PDF proxy in ``store.data_dir`` with embedded
source text, images, OPF metadata, cover thumbnail, internal links, and working named
chapter TOC restored.
"""
from __future__ import annotations

import dataclasses
import hashlib
import html
import html.entities
import html.parser
import io
import json
import os
import posixpath
import re
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pymupdf as fitz
from PIL import Image

EPUB_EXT = ".epub"
EPUB_MIN_PAGES = 1
LAYOUT_VERSION = 1
DEFAULT_PAPER = "a5"
DEFAULT_FONTSIZE = 11.0

# Hardened bounds for untrusted EPUB archives
MAX_ARCHIVE_BYTES = 85 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 2_500
MAX_SINGLE_MEMBER_BYTES = 32 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 160 * 1024 * 1024
MAX_XML_BYTES = 10 * 1024 * 1024
MAX_DATA_URI_BYTES = 2 * 1024 * 1024
MAX_COVER_PIXELS = 36_000_000
MAX_EXPANSION_RATIO = 120.0
_RATIO_CHECK_FLOOR_BYTES = 1 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

_FONT_OBFUSCATION_ALGOS = frozenset({
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#rc",
})
_FONT_EXTS = frozenset({".otf", ".ttf", ".woff", ".woff2", ".pfb", ".eot"})
_BLOCKED_MEMBER_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".vbs", ".swf", ".jar", ".class",
    ".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".sh",
})
_HTML_EXTS = frozenset({".xhtml", ".html", ".htm", ".svg", ".xml"})
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})

_ENTITY_DECL_RE = re.compile(r"<!ENTITY\b", re.I)
_DOCTYPE_RE = re.compile(r"<!DOCTYPE\b[^>\[>]*(?:\[[^\]]*\])?\s*>", re.I | re.S)
_XML_SAFE_ENTITIES = frozenset({"lt", "gt", "amp", "quot", "apos"})
_NAMED_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]{1,31});")

_PAIRED_DANGEROUS_TAG_RE = re.compile(
    r"<\s*(script|iframe|object|applet)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.I | re.S,
)
_VOID_DANGEROUS_TAG_RE = re.compile(
    r"<\s*(?:script|iframe|object|embed|applet|base)\b[^>]*/?\s*>",
    re.I | re.S,
)
_META_REFRESH_RE = re.compile(
    r"<\s*meta\b[^>]*\bhttp-equiv\s*=\s*(?:[\"']?\s*refresh\b)[^>]*/?\s*>",
    re.I | re.S,
)
_EXTERNAL_LINK_TAG_RE = re.compile(
    r"<\s*link\b[^>]*\bhref\s*=\s*([\"'])\s*(?:[a-z][a-z0-9+.\-]*:|//)[^\"']*\1[^>]*/?\s*>",
    re.I | re.S,
)
_EVENT_HANDLER_ATTR_RE = re.compile(
    r"\s+on[a-zA-Z][a-zA-Z0-9_]*\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s/>]+)",
)
_RESOURCE_ATTR_RE = re.compile(
    r"(\s+(?:xlink:href|href|src|poster|data|action|formaction|background))\s*=\s*([\"'])(.*?)\2",
    re.I | re.S,
)
_STYLE_BLOCK_RE = re.compile(r"(<\s*style\b[^>]*>)(.*?)(<\s*/\s*style\s*>)", re.I | re.S)
_STYLE_ATTR_RE = re.compile(r"(\s+style\s*=\s*)([\"'])(.*?)\2", re.I | re.S)
_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?([\"']?)\s*([^\"')\s;]+)\s*\1\s*\)?[^;]*;",
    re.I,
)
_CSS_URL_RE = re.compile(r"url\(\s*([\"']?)(.*?)\1\s*\)", re.I | re.S)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")

_ISBN_CLEAN_RE = re.compile(r"(?:urn:isbn:|isbn[\s:\-]*)(97[89][\d\-\s]{10,16}|[\d\-\s]{9,13}[\dxX])", re.I)
_BARE_ISBN_RE = re.compile(r"^(?:97[89][\d\-]{10,14}|\d{9}[\dxX])$")
_BARE_NUMERAL_CHAPTER_RE = re.compile(r"^(?:[IVXLCDM]{1,6}|\d{1,3})\.?$")
_FRONT_BOILERPLATE_TOC_RE = re.compile(
    r"^(?:"
    r"translated\s+by\b.*|illustrated\s+by\b.*|edited\s+by\b.*"
    r"|(?:the\s+)?millennium\s+fulcrum\s+edition\b.*"
    r"|title\s*page|imprint|halftitle|half[- ]title|frontispiece|copyright(?:\s+page)?"
    r")$",
    re.I,
)


class EpubError(ValueError):
    """User-visible error raised when an EPUB cannot or must not be ingested."""


class EpubEncryptedError(EpubError):
    """Raised when an EPUB uses ZIP encryption or DRM content protection."""


class EpubMalformedError(EpubError):
    """Raised when an EPUB is corrupt, missing required OPF structure, or empty."""


class EpubSecurityError(EpubError):
    """Raised when an EPUB violates archive expansion, member, path, or XML safety bounds."""


@dataclasses.dataclass(frozen=True)
class EpubMetadata:
    title: str
    author: str = ""
    subjects: tuple[str, ...] = ()
    language: str = ""
    publisher: str = ""
    isbn: str = ""
    description: str = ""
    version: str = ""


@dataclasses.dataclass(frozen=True)
class ManifestItem:
    id: str
    href: str
    archive_path: str
    media_type: str
    properties: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class EpubProxyResult:
    source_path: Path
    proxy_pdf_path: Path
    cover_path: Path | None
    sha256: str
    pages: int
    metadata: EpubMetadata
    toc: list[list[Any]]
    reused_cached: bool = False


def is_epub_filename(filename: str | Path | None) -> bool:
    if not filename:
        return False
    return str(filename).strip().lower().endswith(EPUB_EXT)


def ensure_epub_filename(filename: str | None, fallback_stem: str = "uploaded_book") -> str:
    raw = Path((filename or "").strip()).name
    if raw and is_epub_filename(raw):
        return raw
    stem = Path(raw).stem.strip() if raw else ""
    return f"{stem or fallback_stem}{EPUB_EXT}"


def epub_min_pages(pdf_min_pages: int = 12) -> int:
    """Return a lower minimum laid-out page threshold appropriate for reflowable EPUBs."""
    if pdf_min_pages <= 6:
        return 1
    return max(2, pdf_min_pages // 6)


def looks_like_epub_bytes(raw: bytes) -> bool:
    """Fast, bounded check for whether raw bytes represent an EPUB archive."""
    if not raw or len(raw) < 30 or raw[:4] != b"PK\x03\x04":
        return False
    if b"application/epub+zip" in raw[:160]:
        return True
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            infos = zf.infolist()
            if not infos or len(infos) > MAX_ARCHIVE_MEMBERS:
                return False
            names_lower = {i.filename.lower() for i in infos}
            if "meta-inf/container.xml" in names_lower:
                return True
            for info in infos:
                if info.filename == "mimetype" and info.file_size <= 64 and not (info.flag_bits & 0x1):
                    return zf.read(info).strip() == b"application/epub+zip"
    except Exception:
        return False
    return False


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    if ":" in tag:
        return tag.rsplit(":", 1)[1]
    return tag


def _replace_html_entities_for_xml(xml_text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        name = m.group(1)
        if name in _XML_SAFE_ENTITIES:
            return m.group(0)
        cp = html.entities.name2codepoint.get(name)
        return f"&#{cp};" if cp is not None else ""

    return _NAMED_ENTITY_RE.sub(_repl, xml_text)


def _parse_xml_safe(raw_bytes: bytes, *, context: str) -> ET.Element:
    if len(raw_bytes) > MAX_XML_BYTES:
        raise EpubSecurityError(f"EPUB XML document '{context}' exceeds maximum safe size.")
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    if _ENTITY_DECL_RE.search(text):
        raise EpubSecurityError(f"EPUB XML '{context}' contains forbidden ENTITY declarations.")
    cleaned = _DOCTYPE_RE.sub("", text)
    cleaned = _replace_html_entities_for_xml(cleaned)
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise EpubMalformedError(f"Malformed EPUB XML in '{context}'.") from exc


def _normalize_zip_path(raw_name: str) -> str:
    if "\x00" in raw_name:
        raise EpubSecurityError("EPUB archive contains null-byte member names.")
    unix_name = raw_name.replace("\\", "/")
    if unix_name.startswith("/") or re.match(r"^[A-Za-z]:", unix_name):
        raise EpubSecurityError("EPUB archive contains absolute file paths.")
    parts = [p for p in unix_name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise EpubSecurityError("EPUB archive contains path-traversal entries.")
    return "/".join(parts)


def _read_bounded_epub_archive(
    source: Path | bytes,
    *,
    max_archive_bytes: int = MAX_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_single_bytes: int = MAX_SINGLE_MEMBER_BYTES,
    max_total_bytes: int = MAX_TOTAL_UNCOMPRESSED_BYTES,
) -> tuple[dict[str, bytes], str]:
    """Safely read and bound all members of an untrusted EPUB ZIP archive into memory."""
    if isinstance(source, Path):
        try:
            st = source.stat()
        except OSError as exc:
            raise EpubMalformedError("EPUB file could not be read.") from exc
        compressed_size = st.st_size
        if compressed_size <= 0:
            raise EpubMalformedError("EPUB file is empty.")
        if compressed_size > max_archive_bytes:
            raise EpubSecurityError("EPUB archive exceeds maximum supported file size.")
        raw_archive = source.read_bytes()
    else:
        raw_archive = bytes(source)
        compressed_size = len(raw_archive)
        if compressed_size <= 0:
            raise EpubMalformedError("EPUB file is empty.")
        if compressed_size > max_archive_bytes:
            raise EpubSecurityError("EPUB archive exceeds maximum supported file size.")

    sha256 = hashlib.sha256(raw_archive).hexdigest()
    if raw_archive[:4] != b"PK\x03\x04":
        raise EpubMalformedError("Malformed EPUB: file is not a valid ZIP/EPUB archive.")

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw_archive), "r")
    except zipfile.BadZipFile as exc:
        raise EpubMalformedError("Malformed EPUB: corrupt ZIP archive structure.") from exc

    members: dict[str, bytes] = {}
    total_uncompressed = 0

    with zf_ctx as zf:
        infos = zf.infolist()
        if not infos:
            raise EpubMalformedError("Malformed EPUB: archive contains no files.")
        if len(infos) > max_members:
            raise EpubSecurityError(
                f"EPUB archive contains too many entries ({len(infos)} > {max_members})."
            )

        for info in infos:
            if info.flag_bits & 0x1:
                raise EpubEncryptedError("Encrypted or password-protected EPUB archives are not supported.")
            mode_type = (info.external_attr >> 16) & 0o170000
            if mode_type == 0o120000:
                raise EpubSecurityError("EPUB archive contains unsafe symlink entries.")
            if info.is_dir() or info.filename.endswith("/"):
                _normalize_zip_path(info.filename)
                continue
            norm_path = _normalize_zip_path(info.filename)
            if not norm_path:
                continue
            if info.file_size > max_single_bytes:
                raise EpubSecurityError(f"EPUB member '{norm_path}' exceeds maximum safe size.")
            if total_uncompressed + info.file_size > max_total_bytes:
                raise EpubSecurityError("EPUB archive exceeds total safe uncompressed size limit.")

            chunks: list[bytes] = []
            member_bytes = 0
            try:
                with zf.open(info, "r") as fp:
                    while True:
                        buf = fp.read(_READ_CHUNK_BYTES)
                        if not buf:
                            break
                        member_bytes += len(buf)
                        total_uncompressed += len(buf)
                        if member_bytes > max_single_bytes:
                            raise EpubSecurityError(
                                f"EPUB member '{norm_path}' exceeded safe decompression limit."
                            )
                        if total_uncompressed > max_total_bytes:
                            raise EpubSecurityError(
                                "EPUB archive exceeded total safe decompression limit."
                            )
                        if (
                            total_uncompressed >= _RATIO_CHECK_FLOOR_BYTES
                            and (total_uncompressed / max(1, compressed_size)) > MAX_EXPANSION_RATIO
                        ):
                            raise EpubSecurityError(
                                "EPUB archive exceeded safe compression expansion ratio."
                            )
                        chunks.append(buf)
            except (NotImplementedError, RuntimeError) as exc:
                msg = str(exc).lower()
                if "encrypt" in msg or "password" in msg or "compression" in msg:
                    raise EpubEncryptedError(
                        "Encrypted or unsupported compressed EPUB archives are not supported."
                    ) from exc
                raise EpubMalformedError(f"Malformed EPUB entry '{norm_path}'.") from exc
            except zipfile.BadZipFile as exc:
                raise EpubMalformedError(f"Corrupt compressed stream in EPUB entry '{norm_path}'.") from exc

            members[norm_path] = b"".join(chunks)

    if "mimetype" in members:
        mt = members["mimetype"].strip()
        if mt and mt != b"application/epub+zip":
            raise EpubMalformedError("Unsupported archive mimetype (expected application/epub+zip).")

    return members, sha256


def _lookup_member_ci(members: dict[str, bytes], target: str) -> str | None:
    if target in members:
        return target
    low_map = {k.lower(): k for k in members}
    return low_map.get(target.lower())


def _inspect_drm_and_obfuscated_fonts(members: dict[str, bytes]) -> set[str]:
    """Reject DRM-encrypted EPUBs while returning font-only obfuscated paths to omit safely."""
    for drm_marker in ("META-INF/rights.xml", "META-INF/license.lcpl"):
        if _lookup_member_ci(members, drm_marker) is not None:
            raise EpubEncryptedError("Encrypted or DRM-protected EPUB books are not supported.")

    enc_key = _lookup_member_ci(members, "META-INF/encryption.xml")
    if enc_key is None:
        return set()

    root = _parse_xml_safe(members[enc_key], context="META-INF/encryption.xml")
    obfuscated_fonts: set[str] = set()
    enc_data_nodes = [el for el in root.iter() if _local_name(el.tag) == "EncryptedData"]
    if not enc_data_nodes:
        # Empty encryption wrapper with no EncryptedData is benign, unless DRM tags exist
        for el in root.iter():
            if "adept" in el.tag.lower() or "lcp" in el.tag.lower() or "fairplay" in el.tag.lower():
                raise EpubEncryptedError("Encrypted or DRM-protected EPUB books are not supported.")
        return set()

    for ed in enc_data_nodes:
        algo = ""
        uri = ""
        for child in ed.iter():
            lname = _local_name(child.tag)
            if lname == "EncryptionMethod":
                algo = (child.attrib.get("Algorithm") or "").strip().lower()
            elif lname == "CipherReference":
                uri = urllib.parse.unquote((child.attrib.get("URI") or "").strip()).lstrip("/")
        ext = Path(uri).suffix.lower()
        if algo in _FONT_OBFUSCATION_ALGOS and uri and ext in _FONT_EXTS:
            matched = _lookup_member_ci(members, uri)
            if matched:
                obfuscated_fonts.add(matched)
            obfuscated_fonts.add(uri)
        else:
            raise EpubEncryptedError("Encrypted or DRM-protected EPUB books are not supported.")

    return obfuscated_fonts


def _resolve_internal_href(
    base_dir: str,
    raw_href: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> tuple[str | None, str]:
    """Resolve an OPF/NAV/NCX/XHTML relative href into (archive_member_path_or_None, fragment)."""
    href = (raw_href or "").strip()
    if not href or "\x00" in href:
        return None, ""
    if href.startswith("#"):
        return "", href[1:]
    if _SCHEME_RE.match(href) or href.startswith("//"):
        return None, ""

    path_part, frag = (href.split("#", 1) + [""])[:2] if "#" in href else (href, "")
    path_part = path_part.split("?", 1)[0].replace("\\", "/")
    if not path_part:
        return "", frag

    candidates = [path_part, urllib.parse.unquote(path_part)]
    for cand in candidates:
        joined = cand.lstrip("/") if cand.startswith("/") else (
            posixpath.join(base_dir, cand) if base_dir else cand
        )
        norm = posixpath.normpath(joined)
        if norm in ("", ".") or norm.startswith("../") or norm == ".." or norm.startswith("/"):
            continue
        if norm in members:
            return norm, frag
        ci_hit = ci_index.get(norm.lower())
        if ci_hit is not None:
            return ci_hit, frag
    return None, frag


def _is_safe_resource_uri(
    current_dir: str,
    raw_uri: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> bool:
    """Allow only archive-internal relative paths, pure fragments, or bounded safe data:image URIs."""
    u = re.sub(r"[\x00-\x20]+", "", (raw_uri or ""))
    if not u:
        return True
    if u.startswith("#"):
        return True
    if u.startswith("//"):
        return False
    low = u.lower()
    if low.startswith("data:"):
        if len(raw_uri) > MAX_DATA_URI_BYTES:
            return False
        if not re.match(r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[a-z0-9+/=\s]+$", low):
            return False
        return True
    if _SCHEME_RE.match(u):
        return False
    resolved, _ = _resolve_internal_href(current_dir, raw_uri, members, ci_index)
    return resolved is not None


def _sanitize_css_text(
    css_text: str,
    current_dir: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> str:
    def _clean_import(m: re.Match[str]) -> str:
        target = m.group(2).strip()
        if not _is_safe_resource_uri(current_dir, target, members, ci_index):
            return ""
        return m.group(0)

    def _clean_url(m: re.Match[str]) -> str:
        quote, target = m.group(1), m.group(2).strip()
        if not _is_safe_resource_uri(current_dir, target, members, ci_index):
            return "url()"
        return f"url({quote}{target}{quote})"

    out = _CSS_IMPORT_RE.sub(_clean_import, css_text)
    out = _CSS_URL_RE.sub(_clean_url, out)
    return out


def _sanitize_markup_bytes(
    raw_bytes: bytes,
    member_path: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> bytes:
    """Strip scripts, active tags, event handlers, DOCTYPE DTD fetches, and external URIs."""
    if len(raw_bytes) > MAX_XML_BYTES:
        raise EpubSecurityError(f"EPUB content file '{member_path}' exceeds safe XML/XHTML size.")
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    if _ENTITY_DECL_RE.search(text):
        raise EpubSecurityError(f"EPUB content file '{member_path}' contains forbidden ENTITY declarations.")

    current_dir = posixpath.dirname(member_path)
    text = _DOCTYPE_RE.sub("", text)
    text = _PAIRED_DANGEROUS_TAG_RE.sub("", text)
    text = _VOID_DANGEROUS_TAG_RE.sub("", text)
    text = _META_REFRESH_RE.sub("", text)
    text = _EXTERNAL_LINK_TAG_RE.sub("", text)
    text = _EVENT_HANDLER_ATTR_RE.sub("", text)

    def _clean_style_block(m: re.Match[str]) -> str:
        return f"{m.group(1)}{_sanitize_css_text(m.group(2), current_dir, members, ci_index)}{m.group(3)}"

    def _clean_style_attr(m: re.Match[str]) -> str:
        cleaned = _sanitize_css_text(m.group(3), current_dir, members, ci_index)
        return f"{m.group(1)}{m.group(2)}{cleaned}{m.group(2)}"

    def _clean_resource_attr(m: re.Match[str]) -> str:
        attr_prefix, quote, val = m.group(1), m.group(2), m.group(3)
        if _is_safe_resource_uri(current_dir, val, members, ci_index):
            return m.group(0)
        attr_low = attr_prefix.strip().lower()
        if attr_low in ("href", "action", "formaction"):
            return ""
        return ' data-stripped-src=""'

    text = _STYLE_BLOCK_RE.sub(_clean_style_block, text)
    text = _STYLE_ATTR_RE.sub(_clean_style_attr, text)
    text = _RESOURCE_ATTR_RE.sub(_clean_resource_attr, text)
    return text.encode("utf-8")


def _extract_opf_package(
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> tuple[str, EpubMetadata, dict[str, ManifestItem], list[tuple[str, bool]], str | None, str | None]:
    """Parse container.xml + OPF package for metadata, manifest, spine order, NCX id, and cover member."""
    container_key = _lookup_member_ci(members, "META-INF/container.xml")
    if container_key is None:
        raise EpubMalformedError("Malformed EPUB: missing META-INF/container.xml.")

    c_root = _parse_xml_safe(members[container_key], context="META-INF/container.xml")
    opf_raw_path = ""
    for el in c_root.iter():
        if _local_name(el.tag) == "rootfile":
            fp = (el.attrib.get("full-path") or "").strip()
            mt = (el.attrib.get("media-type") or "").strip()
            if fp and (not opf_raw_path or mt == "application/oebps-package+xml"):
                opf_raw_path = fp
                if mt == "application/oebps-package+xml":
                    break
    if not opf_raw_path:
        raise EpubMalformedError("Malformed EPUB: container.xml defines no package rootfile.")

    opf_path, _ = _resolve_internal_href("", opf_raw_path, members, ci_index)
    if not opf_path or opf_path not in members:
        raise EpubMalformedError(f"Malformed EPUB: package file '{opf_raw_path}' is missing.")

    opf_dir = posixpath.dirname(opf_path)
    pkg = _parse_xml_safe(members[opf_path], context=opf_path)
    if _local_name(pkg.tag) != "package":
        raise EpubMalformedError("Malformed EPUB: OPF root element is not <package>.")

    version = (pkg.attrib.get("version") or "").strip()

    # Collect EPUB3 refines (<meta refines="#id" property="...">value</meta>)
    refines: dict[tuple[str, str], str] = {}
    cover_meta_ref = ""
    titles: list[tuple[str, str]] = []
    creators: list[tuple[str, str, str]] = []
    subjects: list[str] = []
    identifiers: list[str] = []
    language = ""
    publisher = ""
    description = ""

    meta_node = next((c for c in pkg if _local_name(c.tag) == "metadata"), None)
    if meta_node is not None:
        for el in meta_node:
            lname = _local_name(el.tag)
            if lname == "meta":
                ref = (el.attrib.get("refines") or "").strip()
                prop = (el.attrib.get("property") or "").strip().lower()
                val = " ".join("".join(el.itertext()).split())
                if ref.startswith("#") and prop and val:
                    refines[(ref[1:], prop)] = val
                name_attr = (el.attrib.get("name") or "").strip().lower()
                content_attr = (el.attrib.get("content") or "").strip()
                if name_attr == "cover" and content_attr and not cover_meta_ref:
                    cover_meta_ref = content_attr

        for el in meta_node:
            lname = _local_name(el.tag)
            el_id = (el.attrib.get("id") or "").strip()
            txt = " ".join("".join(el.itertext()).split()).strip()
            if not txt:
                continue
            if lname == "title":
                titles.append((el_id, txt))
            elif lname == "creator":
                opf_role = ""
                for k, v in el.attrib.items():
                    if _local_name(k) == "role":
                        opf_role = v.strip().lower()
                creators.append((el_id, txt, opf_role))
            elif lname == "subject":
                if txt not in subjects:
                    subjects.append(txt[:80])
            elif lname == "language" and not language:
                language = txt[:24]
            elif lname == "publisher" and not publisher:
                publisher = txt[:100]
            elif lname == "identifier":
                identifiers.append(txt)
            elif lname == "description" and not description:
                plain_desc = re.sub(r"<[^>]+>", " ", txt)
                description = " ".join(plain_desc.split())[:400]

    chosen_title = ""
    for tid, tval in titles:
        if tid and refines.get((tid, "title-type"), "").lower() == "main":
            chosen_title = tval
            break
    if not chosen_title and titles:
        chosen_title = titles[0][1]

    aut_names: list[str] = []
    all_creator_names: list[str] = []
    for cid, cval, opf_role in creators:
        role = opf_role or (refines.get((cid, "role"), "").lower() if cid else "")
        if cval not in all_creator_names:
            all_creator_names.append(cval)
        if not role or role == "aut":
            if cval not in aut_names:
                aut_names.append(cval)
    chosen_author = ", ".join((aut_names or all_creator_names)[:3])[:120]

    isbn = ""
    for ident in identifiers:
        m = _ISBN_CLEAN_RE.search(ident)
        if m:
            isbn = re.sub(r"[\s\-]+", "", m.group(1))
            break
        compact = re.sub(r"[\s\-]+", "", ident)
        if _BARE_ISBN_RE.match(compact):
            isbn = compact
            break

    metadata = EpubMetadata(
        title=chosen_title[:160],
        author=chosen_author,
        subjects=tuple(subjects[:8]),
        language=language,
        publisher=publisher,
        isbn=isbn,
        description=description,
        version=version,
    )

    manifest_node = next((c for c in pkg if _local_name(c.tag) == "manifest"), None)
    spine_node = next((c for c in pkg if _local_name(c.tag) == "spine"), None)
    if manifest_node is None or spine_node is None:
        raise EpubMalformedError("Malformed EPUB: OPF package must contain <manifest> and <spine>.")

    manifest: dict[str, ManifestItem] = {}
    for el in manifest_node:
        if _local_name(el.tag) != "item":
            continue
        item_id = (el.attrib.get("id") or "").strip()
        raw_href = (el.attrib.get("href") or "").strip()
        media_type = (el.attrib.get("media-type") or "").strip().lower()
        props = frozenset(p for p in (el.attrib.get("properties") or "").split() if p and p != "remote-resources")
        if not item_id or not raw_href:
            continue
        arch_path, _ = _resolve_internal_href(opf_dir, raw_href, members, ci_index)
        if not arch_path or arch_path not in members:
            continue
        if Path(arch_path).suffix.lower() in _BLOCKED_MEMBER_EXTS:
            continue
        manifest[item_id] = ManifestItem(
            id=item_id,
            href=raw_href,
            archive_path=arch_path,
            media_type=media_type,
            properties=props,
        )

    spine_toc_id = (spine_node.attrib.get("toc") or "").strip() or None
    spine: list[tuple[str, bool]] = []
    seen_spine_ids: set[str] = set()
    for el in spine_node:
        if _local_name(el.tag) != "itemref":
            continue
        idref = (el.attrib.get("idref") or "").strip()
        linear = (el.attrib.get("linear") or "yes").strip().lower() != "no"
        if idref and idref in manifest and idref not in seen_spine_ids:
            spine.append((idref, linear))
            seen_spine_ids.add(idref)

    if not spine:
        raise EpubMalformedError("Malformed EPUB: spine contains no readable chapter documents.")

    # Resolve cover image member path from EPUB3 cover-image, EPUB2 meta[name=cover], OPF guide, or manifest
    cover_member = _find_cover_image_member(pkg, opf_dir, manifest, cover_meta_ref, members, ci_index)
    return opf_path, metadata, manifest, spine, spine_toc_id, cover_member


def _extract_first_image_from_xhtml(
    xhtml_bytes: bytes,
    xhtml_member_path: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> str | None:
    text = xhtml_bytes.decode("utf-8-sig", errors="replace")
    base_dir = posixpath.dirname(xhtml_member_path)
    for m in re.finditer(r"<\s*(?:img|image)\b[^>]*?\b(?:src|xlink:href|href)\s*=\s*([\"'])(.*?)\1", text, re.I | re.S):
        resolved, _ = _resolve_internal_href(base_dir, m.group(2), members, ci_index)
        if resolved and Path(resolved).suffix.lower() in _IMAGE_EXTS:
            return resolved
    return None


def _is_image_item(item: ManifestItem) -> bool:
    return item.media_type.startswith("image/") and Path(item.archive_path).suffix.lower() in _IMAGE_EXTS


def _find_cover_image_member(
    pkg: ET.Element,
    opf_dir: str,
    manifest: dict[str, ManifestItem],
    cover_meta_ref: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> str | None:
    # 1. EPUB3 manifest properties="cover-image"
    for item in manifest.values():
        if "cover-image" in item.properties and _is_image_item(item):
            return item.archive_path

    # 2. EPUB2 <meta name="cover" content="item_id_or_href"/>
    if cover_meta_ref:
        if cover_meta_ref in manifest:
            item = manifest[cover_meta_ref]
            if _is_image_item(item):
                return item.archive_path
            img = _extract_first_image_from_xhtml(members[item.archive_path], item.archive_path, members, ci_index)
            if img:
                return img
        resolved, _ = _resolve_internal_href(opf_dir, cover_meta_ref, members, ci_index)
        if resolved:
            if Path(resolved).suffix.lower() in _IMAGE_EXTS:
                return resolved
            img = _extract_first_image_from_xhtml(members[resolved], resolved, members, ci_index)
            if img:
                return img

    # 3. OPF <guide><reference type="cover" href="..."/></guide>
    guide_node = next((c for c in pkg if _local_name(c.tag) == "guide"), None)
    if guide_node is not None:
        for el in guide_node:
            if _local_name(el.tag) == "reference" and (el.attrib.get("type") or "").strip().lower() == "cover":
                resolved, _ = _resolve_internal_href(opf_dir, el.attrib.get("href") or "", members, ci_index)
                if resolved:
                    if Path(resolved).suffix.lower() in _IMAGE_EXTS:
                        return resolved
                    img = _extract_first_image_from_xhtml(members[resolved], resolved, members, ci_index)
                    if img:
                        return img

    # 4. Unambiguous cover image item in manifest
    for item in manifest.values():
        if _is_image_item(item):
            stem = Path(item.archive_path).stem.lower()
            if item.id.lower() in ("cover", "cover-image", "cover_image") or stem == "cover":
                return item.archive_path

    return None


def _first_spine_already_has_cover(
    first_item: ManifestItem,
    cover_member: str,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> bool:
    if "cover" in first_item.id.lower() or "cover" in Path(first_item.archive_path).stem.lower():
        return True
    first_img = _extract_first_image_from_xhtml(
        members[first_item.archive_path], first_item.archive_path, members, ci_index
    )
    return first_img == cover_member


def _build_sanitized_epub_bytes(
    members: dict[str, bytes],
    ci_index: dict[str, str],
    obfuscated_fonts: set[str],
    opf_path: str,
    manifest: dict[str, ManifestItem],
    spine: list[tuple[str, bool]],
    cover_member: str | None,
) -> tuple[bytes, list[str]]:
    """Build an in-memory sanitized EPUB ZIP with clean XHTML/CSS and exact spine order."""
    opf_dir = posixpath.dirname(opf_path)
    opf_text = members[opf_path].decode("utf-8-sig", errors="replace")
    if _ENTITY_DECL_RE.search(opf_text):
        raise EpubSecurityError("EPUB OPF contains forbidden ENTITY declarations.")
    opf_text = _DOCTYPE_RE.sub("", opf_text)
    # Remove any external-URL manifest <item> entries and remote-resources property
    opf_text = re.sub(
        r"<\s*(?:[A-Za-z0-9_]+:)?item\b[^>]*\bhref\s*=\s*([\"'])\s*(?:[a-z][a-z0-9+.\-]*:|//)[^\"']*\1[^>]*/?\s*>",
        "",
        opf_text,
        flags=re.I | re.S,
    )
    opf_text = re.sub(r"\bremote-resources\b", "", opf_text)

    spine_archive_paths = [manifest[idref].archive_path for idref, _ in spine]
    extra_members: dict[str, bytes] = {}

    if cover_member and cover_member in members:
        first_item = manifest[spine[0][0]]
        if not _first_spine_already_has_cover(first_item, cover_member, members, ci_index):
            cover_xhtml_name = "__folio_cover__.xhtml"
            cover_xhtml_arch = posixpath.join(opf_dir, cover_xhtml_name) if opf_dir else cover_xhtml_name
            rel_img = posixpath.relpath(cover_member, opf_dir or ".")
            rel_img_quoted = html.escape(rel_img, quote=True)
            cover_xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml">\n'
                '<head><title>Cover</title>'
                '<style type="text/css">body{margin:0;padding:0;text-align:center;}'
                'img{max-width:100%;max-height:96%;}</style></head>\n'
                f'<body><div><img src="{rel_img_quoted}" alt="Cover"/></div></body>\n'
                "</html>"
            ).encode("utf-8")
            extra_members[cover_xhtml_arch] = cover_xhtml
            opf_text = re.sub(
                r"(<\s*(?:[A-Za-z0-9_]+:)?manifest\b[^>]*>)",
                r'\1<item id="__folio_cover_page__" href="__folio_cover__.xhtml" media-type="application/xhtml+xml"/>',
                opf_text,
                count=1,
            )
            opf_text = re.sub(
                r"(<\s*(?:[A-Za-z0-9_]+:)?spine\b[^>]*>)",
                r'\1<itemref idref="__folio_cover_page__"/>',
                opf_text,
                count=1,
            )
            spine_archive_paths = [cover_xhtml_arch, *spine_archive_paths]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out_zf:
        out_zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for path, raw in members.items():
            low = path.lower()
            ext = Path(path).suffix.lower()
            if path == "mimetype":
                continue
            if path in obfuscated_fonts or low in ("meta-inf/encryption.xml", "meta-inf/rights.xml", "meta-inf/license.lcpl"):
                continue
            if ext in _BLOCKED_MEMBER_EXTS:
                continue
            if path == opf_path:
                out_zf.writestr(path, opf_text.encode("utf-8"))
            elif ext == ".css":
                css_txt = raw.decode("utf-8-sig", errors="replace")
                cleaned_css = _sanitize_css_text(css_txt, posixpath.dirname(path), members, ci_index)
                out_zf.writestr(path, cleaned_css.encode("utf-8"))
            elif ext in _HTML_EXTS and low != "meta-inf/container.xml":
                out_zf.writestr(path, _sanitize_markup_bytes(raw, path, members, ci_index))
            elif low == "meta-inf/container.xml":
                _parse_xml_safe(raw, context=path)
                c_txt = _DOCTYPE_RE.sub("", raw.decode("utf-8-sig", errors="replace"))
                out_zf.writestr(path, c_txt.encode("utf-8"))
            else:
                out_zf.writestr(path, raw)
        for extra_path, extra_raw in extra_members.items():
            out_zf.writestr(extra_path, extra_raw)

    return buf.getvalue(), spine_archive_paths


class _NavTocHTMLParser(html.parser.HTMLParser):
    """Resilient fallback parser for EPUB3 <nav epub:type='toc'> documents."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_toc_nav = False
        self._nav_depth = 0
        self._ol_depth = 0
        self._cur_href: str | None = None
        self._cur_text: list[str] = []
        self.entries: list[tuple[int, str, str]] = []
        self._found_typed_toc = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower().rsplit(":", 1)[-1]
        adict = {k.lower(): (v or "") for k, v in attrs}
        if t == "nav":
            if self._in_toc_nav:
                self._nav_depth += 1
                return
            epub_type = adict.get("epub:type", "") or adict.get("type", "")
            role = adict.get("role", "")
            is_toc = ("toc" in epub_type.lower().split()) or (role.lower() == "doc-toc")
            if is_toc:
                if not self._found_typed_toc:
                    self.entries.clear()
                    self._found_typed_toc = True
                self._in_toc_nav = True
                self._nav_depth = 1
                self._ol_depth = 0
            elif not self._found_typed_toc and not self.entries:
                self._in_toc_nav = True
                self._nav_depth = 1
                self._ol_depth = 0
        elif self._in_toc_nav:
            if t in ("ol", "ul"):
                self._ol_depth += 1
            elif t == "a" and self._ol_depth >= 1 and "href" in adict:
                self._cur_href = adict["href"].strip()
                self._cur_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower().rsplit(":", 1)[-1]
        if not self._in_toc_nav:
            return
        if t == "a" and self._cur_href is not None:
            label = " ".join("".join(self._cur_text).split()).strip()
            if label and self._cur_href:
                self.entries.append((max(1, self._ol_depth), label, self._cur_href))
            self._cur_href = None
            self._cur_text = []
        elif t in ("ol", "ul") and self._ol_depth > 0:
            self._ol_depth -= 1
        elif t == "nav":
            self._nav_depth -= 1
            if self._nav_depth <= 0:
                self._in_toc_nav = False

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)


def _parse_epub3_nav_toc(
    manifest: dict[str, ManifestItem],
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> list[tuple[int, str, str, str]]:
    """Return [(level, title, archive_path, fragment), ...] from EPUB3 nav document."""
    nav_item = next((it for it in manifest.values() if "nav" in it.properties), None)
    if nav_item is None:
        return []
    raw = members.get(nav_item.archive_path)
    if not raw:
        return []
    parser = _NavTocHTMLParser()
    parser.feed(raw.decode("utf-8-sig", errors="replace"))
    nav_dir = posixpath.dirname(nav_item.archive_path)
    out: list[tuple[int, str, str, str]] = []
    for lvl, title, raw_href in parser.entries:
        arch, frag = _resolve_internal_href(nav_dir, raw_href, members, ci_index)
        if arch == "":
            arch = nav_item.archive_path
        if arch:
            out.append((lvl, title, arch, frag))
    return out


def _parse_epub2_ncx_toc(
    manifest: dict[str, ManifestItem],
    spine_toc_id: str | None,
    members: dict[str, bytes],
    ci_index: dict[str, str],
) -> list[tuple[int, str, str, str]]:
    """Return [(level, title, archive_path, fragment), ...] from EPUB2 NCX navMap."""
    ncx_item: ManifestItem | None = None
    if spine_toc_id and spine_toc_id in manifest:
        cand = manifest[spine_toc_id]
        if cand.media_type == "application/x-dtbncx+xml" or cand.archive_path.lower().endswith(".ncx"):
            ncx_item = cand
    if ncx_item is None:
        ncx_item = next(
            (
                it
                for it in manifest.values()
                if it.media_type == "application/x-dtbncx+xml" or it.archive_path.lower().endswith(".ncx")
            ),
            None,
        )
    if ncx_item is None or ncx_item.archive_path not in members:
        return []

    try:
        root = _parse_xml_safe(members[ncx_item.archive_path], context=ncx_item.archive_path)
    except EpubError:
        return []

    nav_map = next((el for el in root.iter() if _local_name(el.tag) == "navMap"), None)
    if nav_map is None:
        return []

    ncx_dir = posixpath.dirname(ncx_item.archive_path)
    out: list[tuple[int, str, str, str]] = []

    def _walk(node: ET.Element, depth: int) -> None:
        for child in node:
            if _local_name(child.tag) != "navPoint":
                continue
            label = ""
            src = ""
            for sub in child:
                sname = _local_name(sub.tag)
                if sname == "navLabel":
                    label = " ".join("".join(sub.itertext()).split()).strip()
                elif sname == "content":
                    src = (sub.attrib.get("src") or "").strip()
            if label and src:
                arch, frag = _resolve_internal_href(ncx_dir, src, members, ci_index)
                if arch:
                    out.append((depth, label, arch, frag))
            _walk(child, depth + 1)

    _walk(nav_map, 1)
    return out


class _HeadingHTMLParser(html.parser.HTMLParser):
    """Extract ordered (tag, id, text) headings from a spine XHTML document."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._active_tag: str | None = None
        self._active_id: str = ""
        self._buf: list[str] = []
        self.headings: list[tuple[str, str, str]] = []
        self.doc_title: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower().rsplit(":", 1)[-1]
        if t in ("h1", "h2", "h3", "title") and self._active_tag is None:
            adict = {k.lower(): (v or "") for k, v in attrs}
            self._active_tag = t
            self._active_id = adict.get("id") or adict.get("name") or ""
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower().rsplit(":", 1)[-1]
        if t == self._active_tag:
            txt = " ".join("".join(self._buf).split()).strip()
            if txt:
                if t == "title":
                    if not self.doc_title:
                        self.doc_title = txt
                else:
                    self.headings.append((t, self._active_id, txt))
            self._active_tag = None
            self._active_id = ""
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._active_tag is not None:
            self._buf.append(data)


def _resolve_uri_in_epub_doc(
    epub_doc: fitz.Document,
    arch_path: str,
    frag: str,
    title: str,
    spine_page_ranges: dict[str, tuple[int, int]],
) -> tuple[int, float, float] | None:
    """Resolve (1-based page, x, y) for an internal archive path + optional fragment."""
    n_pages = len(epub_doc)
    uris = []
    if frag:
        uris.append(f"{arch_path}#{frag}")
        uris.append(f"{arch_path}#{urllib.parse.unquote(frag)}")
    uris.append(arch_path)

    for uri in uris:
        try:
            p0, x, y = epub_doc.resolve_link(uri)
        except Exception:
            p0, x, y = -1, 0.0, 0.0
        if isinstance(p0, int) and 0 <= p0 < n_pages:
            # If fragment missed and fell back to base path, refine within spine page range via heading text
            if frag and uri == arch_path and arch_path in spine_page_ranges:
                sp, ep = spine_page_ranges[arch_path]
                needle = " ".join(title.split()).lower()[:28]
                if len(needle) >= 3:
                    for cand_p in range(sp, min(ep, n_pages) + 1):
                        ptxt = " ".join((epub_doc[cand_p - 1].get_text("text") or "").split()).lower()
                        if needle in ptxt:
                            return cand_p, 0.0, 0.0
            return p0 + 1, float(x or 0.0), float(y or 0.0)

    if arch_path in spine_page_ranges:
        sp, ep = spine_page_ranges[arch_path]
        if frag:
            needle = " ".join(title.split()).lower()[:28]
            if len(needle) >= 3:
                for cand_p in range(sp, min(ep, n_pages) + 1):
                    ptxt = " ".join((epub_doc[cand_p - 1].get_text("text") or "").split()).lower()
                    if needle in ptxt:
                        return cand_p, 0.0, 0.0
        return sp, 0.0, 0.0
    return None


def _normalize_toc_title(raw_title: str) -> str:
    t = " ".join((raw_title or "").split()).strip()
    if _BARE_NUMERAL_CHAPTER_RE.fullmatch(t):
        return f"Chapter {t.rstrip('.')}"
    return t[:140]


def _normalize_and_clean_toc(
    entries: list[tuple[int, str, int, float, float]],
    book_title: str,
    n_pages: int,
) -> list[list[Any]]:
    """Sanitize TOC titles, drop front title-page echo boilerplate when real chapters follow, and enforce valid PDF outline hierarchy."""
    if not entries:
        return []

    cleaned: list[tuple[int, str, int, float, float]] = []
    for lvl, raw_title, pg, x, y in entries:
        title = _normalize_toc_title(raw_title)
        if not title:
            continue
        clamped_pg = max(1, min(n_pages, int(pg)))
        cleaned.append((max(1, int(lvl)), title, clamped_pg, float(x), float(y)))

    if not cleaned:
        return []

    # Strip leading front-matter title-echo / edition / translator lines on early pages (p <= 5)
    # ONLY when at least one substantive chapter remains afterwards.
    bt_norm = re.sub(r"[^a-z0-9]+", " ", (book_title or "").lower()).strip()
    idx = 0
    while idx < len(cleaned) - 1:
        lvl, title, pg, _, _ = cleaned[idx]
        t_norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        is_title_echo = bool(bt_norm and len(bt_norm) >= 3 and t_norm == bt_norm)
        is_front_meta = bool(_FRONT_BOILERPLATE_TOC_RE.match(title))
        if pg <= 5 and (is_title_echo or is_front_meta):
            idx += 1
            continue
        break
    if idx > 0 and len(cleaned) - idx >= 1:
        cleaned = cleaned[idx:]

    # Enforce PyMuPDF set_toc level invariant: item[0].level == 1 and item[i].level <= item[i-1].level + 1
    min_lvl = min(item[0] for item in cleaned)
    shifted = [(max(1, item[0] - min_lvl + 1), item[1], item[2], item[3], item[4]) for item in cleaned]
    out: list[list[Any]] = []
    prev_lvl = 0
    for lvl, title, pg, x, y in shifted:
        eff_lvl = 1 if not out else min(lvl, prev_lvl + 1)
        prev_lvl = eff_lvl
        out.append([
            eff_lvl,
            title,
            pg,
            {"kind": fitz.LINK_GOTO, "to": fitz.Point(max(0.0, x), max(0.0, y))},
        ])
    return out


def _build_restored_toc(
    epub_doc: fitz.Document,
    spine_archive_paths: list[str],
    manifest: dict[str, ManifestItem],
    spine_toc_id: str | None,
    members: dict[str, bytes],
    ci_index: dict[str, str],
    book_title: str,
) -> list[list[Any]]:
    """Build working named chapter TOC from EPUB3 NAV, EPUB2 NCX, MuPDF native TOC, or spine headings."""
    n_pages = len(epub_doc)
    spine_page_ranges: dict[str, tuple[int, int]] = {}
    chap_cnt = min(len(spine_archive_paths), epub_doc.chapter_count)
    for idx in range(chap_cnt):
        arch = spine_archive_paths[idx]
        sp = int(epub_doc.page_number_from_location((idx, 0))) + 1
        cnt = max(1, int(epub_doc.chapter_page_count(idx)))
        ep = min(n_pages, sp + cnt - 1)
        if arch not in spine_page_ranges:
            spine_page_ranges[arch] = (sp, ep)

    # 1. Explicit EPUB3 <nav epub:type="toc"> or EPUB2 toc.ncx
    nav_raw = _parse_epub3_nav_toc(manifest, members, ci_index)
    ncx_raw = _parse_epub2_ncx_toc(manifest, spine_toc_id, members, ci_index)
    structured = nav_raw if len(nav_raw) >= len(ncx_raw) and nav_raw else (ncx_raw or nav_raw)

    resolved_entries: list[tuple[int, str, int, float, float]] = []
    for lvl, title, arch, frag in structured:
        loc = _resolve_uri_in_epub_doc(epub_doc, arch, frag, title, spine_page_ranges)
        if loc is not None:
            pg, x, y = loc
            resolved_entries.append((lvl, title, pg, x, y))

    # 2. Fallback to PyMuPDF's native laid-out TOC if structured parse yielded fewer entries
    native_toc = epub_doc.get_toc(simple=False) or []
    if len(native_toc) > len(resolved_entries):
        native_entries: list[tuple[int, str, int, float, float]] = []
        for item in native_toc:
            lvl, title, pg = int(item[0]), str(item[1] or ""), int(item[2])
            dest = item[3] if len(item) > 3 and isinstance(item[3], dict) else {}
            x, y = 0.0, 0.0
            uri = next((k for k in dest if k not in ("kind", "xref", "page", "to", "zoom")), None)
            if uri:
                try:
                    p0, rx, ry = epub_doc.resolve_link(uri)
                    if 0 <= p0 < n_pages:
                        pg, x, y = p0 + 1, float(rx or 0.0), float(ry or 0.0)
                except Exception:
                    pass
            if 1 <= pg <= n_pages and title.strip():
                native_entries.append((lvl, title, pg, x, y))
        if len(native_entries) > len(resolved_entries):
            resolved_entries = native_entries

    toc = _normalize_and_clean_toc(resolved_entries, book_title, n_pages)
    if toc:
        return toc

    # 3. Spine-order XHTML heading fallback when book has no NCX/NAV TOC
    spine_entries: list[tuple[int, str, int, float, float]] = []
    bt_low = (book_title or "").strip().lower()
    content_spine = [p for p in spine_archive_paths if not p.endswith("__folio_cover__.xhtml")]

    for arch in spine_archive_paths:
        if arch.endswith("__folio_cover__.xhtml") or arch not in members:
            continue
        hp = _HeadingHTMLParser()
        hp.feed(members[arch].decode("utf-8-sig", errors="replace"))
        sp, _ = spine_page_ranges.get(arch, (1, n_pages))

        # Single-spine-file book with multiple anchored headings
        if len(content_spine) == 1 and len(hp.headings) >= 2:
            for htag, hid, htxt in hp.headings:
                lvl = 1 if htag == "h1" else 2
                loc = _resolve_uri_in_epub_doc(epub_doc, arch, hid, htxt, spine_page_ranges)
                pg, x, y = loc if loc is not None else (sp, 0.0, 0.0)
                spine_entries.append((lvl, htxt, pg, x, y))
            break

        heading = ""
        hid = ""
        for _, cand_id, cand_txt in hp.headings:
            if cand_txt.strip():
                heading = cand_txt.strip()
                hid = cand_id
                break
        if not heading and hp.doc_title and hp.doc_title.strip().lower() != bt_low:
            heading = hp.doc_title.strip()
        if not heading:
            stem = re.sub(r"[_\-]+", " ", Path(arch).stem).strip()
            if stem.lower() in ("cover", "nav", "toc"):
                continue
            heading = stem.title() if any(c.isalpha() for c in stem) else f"Chapter {len(spine_entries) + 1}"
        if heading.lower() in ("cover", "table of contents", "contents"):
            continue
        loc = _resolve_uri_in_epub_doc(epub_doc, arch, hid, heading, spine_page_ranges)
        pg, x, y = loc if loc is not None else (sp, 0.0, 0.0)
        spine_entries.append((1, heading, pg, x, y))

    return _normalize_and_clean_toc(spine_entries, book_title, n_pages)


def _restore_internal_links(epub_links_by_page: list[list[dict[str, Any]]], pdf_doc: fitz.Document) -> None:
    """Copy resolved internal LINK_GOTO page links onto the PDF proxy and strip external URI links."""
    n_pages = min(len(epub_links_by_page), len(pdf_doc))
    for pno in range(n_pages):
        ppg = pdf_doc[pno]
        for old_lnk in list(ppg.get_links()):
            ppg.delete_link(old_lnk)
        for lnk in epub_links_by_page[pno]:
            if lnk.get("kind") == fitz.LINK_GOTO:
                target_page = int(lnk.get("page", -1))
                if 0 <= target_page < len(pdf_doc):
                    ppg.insert_link({
                        "kind": fitz.LINK_GOTO,
                        "from": lnk["from"],
                        "page": target_page,
                        "to": lnk.get("to", fitz.Point(0.0, 0.0)),
                    })


def _save_cover_thumbnail(
    cover_path: Path,
    cover_bytes: bytes | None,
    pdf_doc: fitz.Document,
) -> Path | None:
    """Save crisp RGB JPEG cover thumbnail from OPF cover bytes, falling back to page 1 of PDF proxy."""
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    if cover_bytes:
        try:
            with Image.open(io.BytesIO(cover_bytes)) as src_im:
                w, h = src_im.size
                if w > 0 and h > 0 and (w * h) <= MAX_COVER_PIXELS:
                    if src_im.mode in ("RGBA", "LA") or (src_im.mode == "P" and "transparency" in src_im.info):
                        rgba = src_im.convert("RGBA")
                        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                        canvas.paste(rgba, mask=rgba.split()[3])
                        rgb = canvas
                    else:
                        rgb = src_im.convert("RGB")
                    if rgb.width > 360:
                        new_h = max(1, int(rgb.height * 360 / rgb.width))
                        rgb = rgb.resize((360, new_h), Image.Resampling.LANCZOS)
                    rgb.save(cover_path, format="JPEG", quality=86, optimize=True)
                    return cover_path
        except Exception:
            pass

    if len(pdf_doc) >= 1:
        pix = pdf_doc[0].get_pixmap(dpi=95, alpha=False)
        im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        if im.width > 360:
            im = im.resize((360, max(1, int(im.height * 360 / im.width))), Image.Resampling.LANCZOS)
        im.save(cover_path, format="JPEG", quality=84, optimize=True)
        return cover_path
    return None


def _atomic_write_bytes(dest: Path, payload: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(payload)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_epub_pdf_proxy(
    source: Path | bytes,
    *,
    proxy_pdf_path: Path,
    source_path: Path | None = None,
    cover_path: Path | None = None,
    paper: str = DEFAULT_PAPER,
    fontsize: float = DEFAULT_FONTSIZE,
) -> EpubProxyResult:
    """Validate & sanitize an EPUB2/3 archive and generate a deterministic PDF proxy with TOC & metadata."""
    members, sha256 = _read_bounded_epub_archive(source)
    obfuscated_fonts = _inspect_drm_and_obfuscated_fonts(members)
    ci_index = {k.lower(): k for k in members}

    opf_path, metadata, manifest, spine, spine_toc_id, cover_member = _extract_opf_package(members, ci_index)
    sanitized_epub, spine_archive_paths = _build_sanitized_epub_bytes(
        members, ci_index, obfuscated_fonts, opf_path, manifest, spine, cover_member
    )

    try:
        epub_doc = fitz.open(stream=sanitized_epub, filetype="epub")
    except Exception as exc:
        raise EpubMalformedError("Malformed EPUB: layout engine could not open package.") from exc

    with epub_doc:
        epub_doc.layout(rect=fitz.paper_rect(paper), fontsize=fontsize)
        n_pages = len(epub_doc)
        if n_pages < EPUB_MIN_PAGES:
            raise EpubMalformedError("EPUB contains no readable pages.")

        restored_toc = _build_restored_toc(
            epub_doc, spine_archive_paths, manifest, spine_toc_id, members, ci_index, metadata.title
        )
        epub_links_by_page = [epub_doc[pno].get_links() for pno in range(n_pages)]
        raw_pdf_bytes = epub_doc.convert_to_pdf()

    with fitz.open("pdf", raw_pdf_bytes) as pdf_doc:
        total_chars = 0
        total_images = 0
        sample_limit = min(len(pdf_doc), 12)
        for idx in range(sample_limit):
            pg = pdf_doc[idx]
            total_chars += len((pg.get_text("text") or "").strip())
            total_images += len(pg.get_images())
            if total_chars >= 20 or total_images >= 2:
                break
        if total_chars == 0 and total_images == 0:
            raise EpubMalformedError("EPUB contains no readable chapter text or illustrations.")

        _restore_internal_links(epub_links_by_page, pdf_doc)

        if restored_toc:
            pdf_doc.set_toc(restored_toc)

        kw_parts: list[str] = []
        if metadata.isbn:
            kw_parts.append(f"ISBN {metadata.isbn}")
        if metadata.language:
            kw_parts.append(f"lang:{metadata.language}")
        if metadata.publisher:
            kw_parts.append(metadata.publisher)

        pdf_doc.set_metadata({
            "title": metadata.title,
            "author": metadata.author,
            "subject": ", ".join(metadata.subjects)[:240],
            "keywords": "; ".join(kw_parts)[:240],
            "creator": metadata.publisher[:100] if metadata.publisher else "EPUB",
            "producer": "Folio EPUB Proxy (PyMuPDF)",
        })

        final_pdf_bytes = pdf_doc.tobytes(deflate=True, garbage=3)
        _atomic_write_bytes(proxy_pdf_path, final_pdf_bytes)

        saved_cover: Path | None = None
        if cover_path is not None:
            raw_cover = members.get(cover_member) if cover_member else None
            saved_cover = _save_cover_thumbnail(cover_path, raw_cover, pdf_doc)

        simple_toc = pdf_doc.get_toc() or []
        final_pages = len(pdf_doc)

    eff_source = (source_path or (source if isinstance(source, Path) else proxy_pdf_path)).resolve()
    return EpubProxyResult(
        source_path=eff_source,
        proxy_pdf_path=proxy_pdf_path.resolve(),
        cover_path=saved_cover,
        sha256=sha256,
        pages=final_pages,
        metadata=metadata,
        toc=simple_toc,
        reused_cached=False,
    )


def ensure_epub_pdf_proxy(
    epub_path: Path,
    *,
    data_dir: Path,
    book_id: str,
    covers_dir: Path | None = None,
    paper: str = DEFAULT_PAPER,
    fontsize: float = DEFAULT_FONTSIZE,
) -> EpubProxyResult:
    """Return a cached deterministic PDF proxy in ``data_dir/epub_proxies`` or build/refresh it atomically."""
    resolved_src = epub_path.resolve()
    proxy_dir = data_dir / "epub_proxies"
    proxy_dir.mkdir(parents=True, exist_ok=True)
    proxy_pdf = proxy_dir / f"{book_id}.pdf"
    meta_sidecar = proxy_dir / f"{book_id}.json"
    cover_target = (covers_dir / f"{book_id}.jpg") if covers_dir is not None else None

    try:
        st = resolved_src.stat()
    except OSError as exc:
        raise EpubMalformedError("EPUB file could not be accessed.") from exc
    if st.st_size <= 0:
        raise EpubMalformedError("EPUB file is empty.")
    if st.st_size > MAX_ARCHIVE_BYTES:
        raise EpubSecurityError("EPUB archive exceeds maximum supported file size.")

    with resolved_src.open("rb") as fp:
        cur_sha256 = hashlib.file_digest(fp, "sha256").hexdigest()

    if proxy_pdf.is_file() and meta_sidecar.is_file():
        try:
            cached = json.loads(meta_sidecar.read_text(encoding="utf-8"))
            if (
                cached.get("sha256") == cur_sha256
                and cached.get("layout_version") == LAYOUT_VERSION
                and cached.get("paper") == paper
                and float(cached.get("fontsize", 0.0)) == float(fontsize)
            ):
                with fitz.open(proxy_pdf) as pdf_doc:
                    pages = len(pdf_doc)
                    if pages >= EPUB_MIN_PAGES:
                        if cover_target is not None and not cover_target.is_file():
                            _save_cover_thumbnail(cover_target, None, pdf_doc)
                        m_raw = cached.get("metadata") or {}
                        meta_obj = EpubMetadata(
                            title=str(m_raw.get("title") or ""),
                            author=str(m_raw.get("author") or ""),
                            subjects=tuple(m_raw.get("subjects") or ()),
                            language=str(m_raw.get("language") or ""),
                            publisher=str(m_raw.get("publisher") or ""),
                            isbn=str(m_raw.get("isbn") or ""),
                            description=str(m_raw.get("description") or ""),
                            version=str(m_raw.get("version") or ""),
                        )
                        return EpubProxyResult(
                            source_path=resolved_src,
                            proxy_pdf_path=proxy_pdf.resolve(),
                            cover_path=cover_target if (cover_target and cover_target.is_file()) else None,
                            sha256=cur_sha256,
                            pages=pages,
                            metadata=meta_obj,
                            toc=pdf_doc.get_toc() or [],
                            reused_cached=True,
                        )
        except Exception:
            pass

    res = build_epub_pdf_proxy(
        resolved_src,
        proxy_pdf_path=proxy_pdf,
        source_path=resolved_src,
        cover_path=cover_target,
        paper=paper,
        fontsize=fontsize,
    )
    sidecar_payload = {
        "sha256": res.sha256,
        "source_path": str(resolved_src),
        "layout_version": LAYOUT_VERSION,
        "paper": paper,
        "fontsize": fontsize,
        "pages": res.pages,
        "metadata": dataclasses.asdict(res.metadata),
    }
    _atomic_write_bytes(meta_sidecar, json.dumps(sidecar_payload, ensure_ascii=False).encode("utf-8"))
    return res
