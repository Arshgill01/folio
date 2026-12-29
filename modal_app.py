"""Modal ASGI deployment for Folio (live public demo with real Sarvam API calls + browser PDF upload)."""
from __future__ import annotations

import os
import sys

import modal

app = modal.App("folio")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")
    .pip_install(
        "fastapi>=0.115,<1",
        "uvicorn>=0.32,<1",
        "httpx>=0.27,<1",
        "pymupdf>=1.25,<2",
        "pillow>=10,<12",
        "python-multipart>=0.0.12,<1",
        "pydantic>=2.8,<3",
    )
    .add_local_dir(
        ".",
        remote_path="/root/folio",
        ignore=[
            ".git",
            ".pytest_cache",
            ".ruff_cache",
            ".env*",
            ".ui_captures",
            "__pycache__",
            "docs",
            "tests",
            ".folio",
            "demo_library",
            "*.db",
            "*.wav",
            "*.webm",
        ],
    )
)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("sarvam-api-key")],
    memory=512,
    # Uploads and SQLite sessions are container-local. Route a visit to one instance.
    max_containers=1,
    scaledown_window=300,
    timeout=120,
)
@modal.concurrent(max_inputs=20)
@modal.asgi_app()
def web():
    os.environ.setdefault("FOLIO_DATA_DIR", "/tmp/folio_data")
    os.environ.setdefault("FOLIO_MEMORY_DIR", "/tmp/ReadingMemory")
    os.environ.setdefault("FOLIO_PUBLIC_MODE", "1")
    if "/root/folio" not in sys.path:
        sys.path.insert(0, "/root/folio")
    from app import app as fastapi_app

    return fastapi_app
