"""FastAPI server for Folio — turn forgotten books into finishable chapters and remembered ideas."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import book_find
import edition
import hosted_shelf
import tomorrow
import library as lib_mod
import make_demo_library
import sarvam as sv

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
_visitor = ContextVar[str]("folio_sid")


class LibraryResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        body = super().render(content)
        # Hosted file paths contain the HttpOnly session credential.
        sid = _visitor.get(None)
        return body.replace(f"/sessions/{sid}".encode(), b"") if sid else body


app = FastAPI(title="Folio", version="1.1.0", default_response_class=LibraryResponse)

app.include_router(book_find.router)
app.include_router(edition.router)
app.include_router(tomorrow.router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

_store: lib_mod.LibraryStore | None = None
_rate_hits: dict[str, list[float]] = defaultdict(list)


@app.middleware("http")
async def visitor_session(request: Request, call_next):
    if not _is_public_mode():
        return await call_next(request)
    cookie = request.cookies.get("folio_sid", "")
    sid = cookie if re.fullmatch(r"[a-f0-9]{16,32}", cookie) else secrets.token_hex(16)
    token = _visitor.set(sid)
    try:
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        # Renewed on every visit, so closing the browser does not lose the shelf.
        response.set_cookie("folio_sid", sid, max_age=hosted_shelf.KEEP_DAYS * 86400, httponly=True, samesite="lax", secure=request.url.scheme == "https")
        if (request.method != "GET" or request.url.path == "/api/library") and response.status_code < 400:
            store = get_store()
            hosted_shelf.keep(sid, store.data_dir, store.memory_dir)
        return response
    finally:
        _visitor.reset(token)


_opening = threading.Lock()


@lru_cache(maxsize=32)
def _visitor_store(data: Path, memory: Path, sid: str) -> lib_mod.LibraryStore:
    hosted_shelf.restore(sid, data / "sessions" / sid, memory / "sessions" / sid)
    store = lib_mod.LibraryStore(data / "sessions" / sid, memory / "sessions" / sid)
    hosted_shelf.install_seed(store)  # A page left open across a server restart still finds its sample books.
    return store


def get_store() -> lib_mod.LibraryStore:
    global _store
    if _is_public_mode():
        with _opening:
            return _visitor_store(
                Path(os.environ.get("FOLIO_DATA_DIR", Path.home() / ".folio")),
                Path(os.environ.get("FOLIO_MEMORY_DIR", Path.home() / "ReadingMemory")),
                _visitor.get(),
            )
    if _store is None:
        _store = lib_mod.LibraryStore()
    return _store


def get_sarvam() -> sv.SarvamClient | None:
    key = os.environ.get("SARVAM_API_KEY", "").strip()
    return sv.SarvamClient(key) if key else None


def _is_public_mode() -> bool:
    return os.environ.get("FOLIO_PUBLIC_MODE", "").strip().lower() in ("1", "true", "yes")


def _check_rate_limit(request: Request, max_per_hour: int = 300) -> None:
    """Gentle per-IP throttle only on hosted public deployments to protect API credits."""
    if not _is_public_mode():
        return
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    # Sentence narration and page turns must not exhaust the allowance for memory checks.
    if request.url.path == "/api/speak":
        ip, max_per_hour = "speech:" + ip, 900
    elif request.url.path.endswith(("/blocks", "/text")):
        ip, max_per_hour = "reader:" + ip, 1500
    now = time.time()
    recent = [t for t in _rate_hits[ip] if now - t < 3600]
    if len(recent) >= max_per_hour:
        raise HTTPException(status_code=429, detail="Hourly live demo limit reached for this IP. Try again shortly or run locally with your own SARVAM_API_KEY.")
    recent.append(now)
    _rate_hits[ip] = recent


def _default_mac_folders() -> list[str]:
    if _is_public_mode():
        return []
    home = Path.home()
    out = []
    for name in ("Downloads", "Documents"):
        p = home / name
        if p.is_dir():
            out.append(str(p))
    return out


class ScanRequest(BaseModel):
    preset: str = "demo"  # "demo" | "mac_default" | "custom"
    folders: list[str] = []
    clear_existing: bool = True
    max_files: int = 45
    min_pages: int = 12


class RecommendRequest(BaseModel):
    intent: str
    max_minutes: int | None = Field(None, ge=1, le=1440)
    wpm: int = Field(220, ge=80, le=600)
    shelf_paces: dict[str, Annotated[int, Field(ge=80, le=500)]] = Field(default_factory=dict, max_length=16)


class OverrideRequest(BaseModel):
    override: str | None = None  # "book" | "hide" | None


class RecallRequest(BaseModel):
    chapter_id: str
    transcript: str
    input_mode: str = "text"
    start_page: int | None = None
    end_page: int | None = None


class VerifyRequest(RecallRequest):
    challenge: dict[str, Any]


class ProgressRequest(BaseModel):
    page: int


class BookmarkRequest(ProgressRequest):
    block_idx: int | None = None


class TranslateRequest(BaseModel):
    target_language: str = "hi-IN"
    source_language: str = "en-IN"
    page: int | None = None


class UnfoldRequest(BaseModel):
    page: int
    block_idx: int
    paragraph_text: str
    language_code: str = "en-IN"


class SpeakRequest(BaseModel):
    text: str
    language_code: str = "en-IN"


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    store = get_store()
    demo_dir = make_demo_library.ensure_demo_library()
    return {
        "status": "ok",
        "live_api_configured": bool(os.environ.get("SARVAM_API_KEY", "").strip()),
        "public_mode": _is_public_mode(),
        "book_count": store.count_books(),
        "demo_dir": str(demo_dir),
        "memory_dir": str(store.memory_dir),
        "default_mac_folders": _default_mac_folders(),
        "indian_languages": sv.INDIAN_LANGUAGES,
        "languages": sv.SUPPORTED_LANGUAGES,
    }


@app.get("/api/languages")
async def list_languages() -> dict[str, Any]:
    return {
        "languages": sv.SUPPORTED_LANGUAGES,
        "indian_languages": sv.INDIAN_LANGUAGES,
        "indian_language_count": len(sv.INDIAN_LANGUAGES),
    }


@app.get("/api/library")
async def get_library() -> dict[str, Any]:
    store = get_store()
    if store.count_books() == 0 and not (_is_public_mode() and hosted_shelf.install_seed(store)):
        demo_dir = make_demo_library.ensure_demo_library()
        # Reuse the shared demo PDFs without paying for live triage on every visitor's first load.
        await store.scan_folders(
            [demo_dir], sarvam=None if _is_public_mode() else get_sarvam(),
            min_pages=4, max_files=30, clear_existing=False,
        )
    return _shelf_response(store.get_library_state())


def _shelf_response(state: dict[str, Any]) -> dict[str, Any]:
    state["live_api_configured"] = bool(os.environ.get("SARVAM_API_KEY", "").strip())
    state["public_mode"] = _is_public_mode()
    state["languages"] = sv.SUPPORTED_LANGUAGES
    tomorrow.decorate(get_store(), state)
    return state


@app.post("/api/scan")
async def scan_folders(req: ScanRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    store = get_store()
    if req.preset == "demo":
        folders = [make_demo_library.ensure_demo_library()]
        min_pages = 4
    elif req.preset == "mac_default":
        folders = [Path(p) for p in _default_mac_folders()]
        min_pages = max(8, req.min_pages)
    else:
        if _is_public_mode():
            raise HTTPException(status_code=400, detail="Upload a PDF or EPUB directly in the browser on the hosted demo, or run locally to scan disk folders.")
        folders = [Path(p).expanduser() for p in req.folders if p.strip()]
        min_pages = max(4, req.min_pages)

    valid = [f for f in folders if f.exists() and f.is_dir()]
    if not valid:
        raise HTTPException(status_code=400, detail="No valid readable folder found for the supplied path(s).")

    stats = await store.scan_folders(
        valid,
        sarvam=get_sarvam(),
        min_pages=min_pages,
        max_files=min(150, max(5, req.max_files)),
        clear_existing=req.clear_existing,
    )
    state = store.get_library_state()
    state["scan_stats"] = stats
    return _shelf_response(state)


@app.post("/api/upload")
async def upload_pdf(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    _check_rate_limit(request)
    raw = await file.read(15 * 1024 * 1024 + 1)
    try:
        res = await get_store().ingest_uploaded_pdf(file.filename or "uploaded.pdf", raw, sarvam=get_sarvam())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    res["library"] = _shelf_response(get_store().get_library_state())
    return res


@app.get("/api/books/{book_id}")
async def get_book(book_id: str) -> dict[str, Any]:
    book = get_store().get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found.")
    return book


@app.post("/api/books/{book_id}/override")
async def override_book(book_id: str, req: OverrideRequest) -> dict[str, Any]:
    if req.override not in (None, "book", "hide"):
        raise HTTPException(status_code=400, detail="override must be 'book', 'hide', or null.")
    return _shelf_response(get_store().set_user_override(book_id, req.override))


@app.post("/api/books/{book_id}/rescue")
async def rescue_book(
    book_id: str,
    request: Request,
    language: str = Query(default="en-IN"),
) -> dict[str, Any]:
    _check_rate_limit(request)
    sarvam = get_sarvam()
    if not sarvam:
        raise HTTPException(status_code=400, detail="Set SARVAM_API_KEY to rescue scanned PDFs via Document AI.")
    try:
        res = await get_store().rescue_scanned_book(book_id, sarvam, language=language)
        res["library"] = _shelf_response(get_store().get_library_state())
        return res
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/books/{book_id}/cover")
async def get_cover(book_id: str) -> FileResponse:
    p = get_store().get_cover_path(book_id)
    if not p:
        raise HTTPException(status_code=404, detail="Cover not found.")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/books/{book_id}/page/{page_num}")
async def get_page_image(book_id: str, page_num: int, dpi: int = Query(default=165, ge=90, le=240)) -> Response:
    try:
        png = get_store().render_page_png(book_id, page_num, dpi=dpi)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=300"})


@app.post("/api/recommend")
async def recommend(req: RecommendRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    intent = req.intent.strip()
    if len(intent) < 2:
        raise HTTPException(status_code=400, detail="Enter a mood, topic, or time budget.")
    try:
        return await get_store().recommend_chapters(intent, sarvam=get_sarvam(), max_minutes=req.max_minutes, wpm=req.wpm, shelf_paces=req.shelf_paces)
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/chapters/{chapter_id}/session")
def plan_session(
    chapter_id: str,
    minutes: int = Query(10, ge=1, le=600),
    wpm: int = Query(220, ge=80, le=500),
) -> dict[str, Any]:
    ch = get_store().get_chapter(chapter_id)
    if not ch or ch["completed_at"]:
        raise HTTPException(status_code=404, detail="Chapter unavailable or finished.")
    from ranking import fit_sitting, plan_to_finish
    store = get_store()
    counts = store.page_counts(ch["book_id"])
    fit = fit_sitting(ch, minutes, wpm, {ch["book_path"]: dict(enumerate(counts, 1))})
    if not fit:
        return {"pick": None, "reason": "No whole page fits. Try a longer sitting or check the PDF."}
    fields = ("id", "book_id", "title", "start_page", "end_page", "chapter_start_page", "chapter_end_page", "est_min")
    chapters = store.get_book(ch["book_id"])["chapters"]
    plan = plan_to_finish(chapters, counts, minutes, wpm)
    return {"pick": {k: fit[k] for k in fields}, "remaining": plan}


@app.post("/api/chapters/{chapter_id}/finish")
async def finish(chapter_id: str) -> dict[str, Any]:
    try:
        return _shelf_response(get_store().finish_chapter(chapter_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/reopen")
async def reopen(chapter_id: str) -> dict[str, Any]:
    try:
        return _shelf_response(get_store().reopen_chapter(chapter_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/bookmark")
async def bookmark(chapter_id: str, req: BookmarkRequest) -> dict[str, Any]:
    try:
        return _shelf_response(get_store().bookmark(chapter_id, req.page, req.block_idx))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/progress")
async def save_progress(chapter_id: str, req: ProgressRequest) -> dict[str, Any]:
    try:
        return get_store().save_chapter_progress(chapter_id, req.page)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/chapters/{chapter_id}/text")
async def page_text(chapter_id: str, page: int, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        text = await get_store().get_page_clean_text(chapter_id, page, sarvam=get_sarvam())
        chapter = get_store().get_chapter(chapter_id)
        anchors = lib_mod.cached_ocr_blocks(chapter, page)
        if anchors and "\n\n".join(a["text"] for a in anchors) == text:
            return {"page": page, "text": text, "ocr_blocks": anchors}
        return {"page": page, "text": text}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (sv.SarvamAPIError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail="Could not extract this page. Try the original PDF.") from exc


@app.post("/api/chapters/{chapter_id}/reflow")
async def chapter_reflow(chapter_id: str, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().get_chapter_reflow(chapter_id, sarvam=get_sarvam())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/chapters/{chapter_id}/blocks")
async def chapter_blocks(
    chapter_id: str,
    request: Request,
    page: int = Query(..., ge=1),
) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().get_page_blocks(chapter_id, page, sarvam=get_sarvam())
    except ValueError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/unfold")
async def chapter_unfold(chapter_id: str, req: UnfoldRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().unfold_chapter_paragraph(
            chapter_id,
            page=req.page,
            block_idx=req.block_idx,
            paragraph_text=req.paragraph_text,
            language_code=req.language_code,
            sarvam=get_sarvam(),
        )
    except ValueError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/translate")
async def chapter_translate(chapter_id: str, req: TranslateRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().translate_chapter(
            chapter_id,
            req.target_language,
            source_language=req.source_language,
            sarvam=get_sarvam(),
            page=req.page,
        )
    except ValueError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/recap")
async def chapter_recap(
    chapter_id: str, request: Request, page: int | None = None, language_code: str = "en-IN"
) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().get_previously_on(
            chapter_id, sarvam=get_sarvam(), page=page, language_code=language_code
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/speak")
async def speak_recap(req: SpeakRequest, request: Request) -> Response:
    _check_rate_limit(request)
    sarvam = get_sarvam()
    if not sarvam:
        raise HTTPException(status_code=400, detail="Set SARVAM_API_KEY to listen via Sarvam Bulbul.")
    txt = req.text.strip()
    if len(txt) < 3:
        raise HTTPException(status_code=400, detail="No recap text available to read aloud.")
    clip = hosted_shelf.speech_file(txt, req.language_code) if _is_public_mode() else None
    if clip and clip.is_file():
        return Response(content=clip.read_bytes(), media_type="audio/wav", headers={"X-Sarvam-Language": req.language_code})
    try:
        async with httpx.AsyncClient(timeout=45.0) as http:
            spoken_txt = txt
            # If user selected an Indian language and recap text is English, translate first so Bulbul speaks natively
            if req.language_code in sv.LANGUAGE_BY_CODE and req.language_code != "en-IN":
                ascii_letters = sum(1 for ch in txt if "a" <= ch.lower() <= "z")
                all_letters = sum(1 for ch in txt if ch.isalpha())
                if all_letters > 0 and (ascii_letters / all_letters) > 0.7:
                    tr = await sarvam.translate_text(http, txt[:450], req.language_code, "en-IN")
                    if tr.get("translated_text"):
                        spoken_txt = tr["translated_text"]
            res = await sarvam.speak_text(http, spoken_txt, target_language_code=req.language_code)
        if clip:
            clip.parent.mkdir(exist_ok=True)
            part = clip.with_suffix(f".{secrets.token_hex(4)}")
            part.write_bytes(res["audio_wav"])
            part.replace(clip)
        return Response(
            content=res["audio_wav"],
            media_type="audio/wav",
            headers={"X-Sarvam-Model": res["model"], "X-Sarvam-Language": res["language_code"]},
        )
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/dictate")
async def dictate(
    request: Request,
    file: UploadFile = File(...),
    vocab_json: str = Form(default="[]"),
    language_code: str = Form(default="unknown"),
) -> dict[str, Any]:
    _check_rate_limit(request)
    sarvam = get_sarvam()
    if not sarvam:
        raise HTTPException(status_code=400, detail="Set SARVAM_API_KEY to transcribe spoken recall via Sarvam Dictate.")
    raw = await file.read(15 * 1024 * 1024 + 1)
    if len(raw) < 256:
        raise HTTPException(status_code=400, detail="Audio recording was too short.")
    try:
        vocab = json.loads(vocab_json)
        if not isinstance(vocab, list):
            vocab = []
    except json.JSONDecodeError:
        vocab = []
    try:
        async with httpx.AsyncClient(timeout=45.0) as http:
            return await sarvam.dictate_audio(
                http,
                raw,
                filename=file.filename or "recall.webm",
                vocab_hints=[str(v) for v in vocab],
                language_code=language_code,
            )
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/recall")
async def submit_recall(req: RecallRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        result = await get_store().evaluate_recall(
            req.chapter_id,
            req.transcript,
            input_mode=req.input_mode,
            sarvam=get_sarvam(),
            start_page=req.start_page,
            end_page=req.end_page,
        )
        result["library"] = _shelf_response(get_store().get_library_state())
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/chapters/{chapter_id}/challenge")
async def challenge(chapter_id: str, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    try:
        return await get_store().build_transfer_challenge(chapter_id, sarvam=get_sarvam())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/recall/verify")
async def verify(req: VerifyRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request)
    store = get_store()
    try:
        result = await store.verify_transfer_challenge(
            req.chapter_id, req.challenge, req.transcript, req.input_mode, get_sarvam()
        )
        result["library"] = _shelf_response(store.get_library_state())
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sv.SarvamAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
