"""Playwright E2E verification & desktop/mobile screenshot capture for Worktree 2:
Tactile Bilingual & Crux Margin + Page-Specific Translation Fix.

Verifies against a live local server:
  1. Untouched desktop PDF page (1440x960): single subtle outer-margin crux pencil tick, zero text pre-highlighting.
  2. Unfolded desktop PDF page (1440x960): single amber-highlighted paragraph on real PDF + reversible Hindi margin in aside.recap.
  3. Page-specific translated Clean Text: flipping Page 5 -> Page 6 fetches distinct Hindi translations (never frozen).
  4. Mobile unfolded state (390x844): unfolded Hindi margin directly beneath the PDF page card with Close.
  5. Zero console errors and zero page errors.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 8774
BASE_URL = f"http://127.0.0.1:{PORT}"
CAP_DIR = Path(os.environ.get("CAPTURE_DIR", ROOT / ".ui_captures"))
DEFAULT_SECRET_FILE = Path("/Users/arshdeepsingh/.t3/userdata/secrets/files/01394b23f849061b50134c97da061e88")


def _load_env_with_key() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("SARVAM_API_KEY", "").strip():
        secret_path = Path(env.get("SARVAM_SECRET_FILE", str(DEFAULT_SECRET_FILE)))
        if secret_path.is_file():
            env["SARVAM_API_KEY"] = secret_path.read_text(encoding="utf-8").strip()
    return env


def wait_for_server(url: str, timeout_s: float = 15.0) -> None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            if httpx.get(f"{url}/api/health", timeout=1.5).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Server did not start at {url}")


def main() -> None:
    CAP_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        env = _load_env_with_key()
        env["FOLIO_DATA_DIR"] = str(Path(td) / "data")
        env["FOLIO_MEMORY_DIR"] = str(Path(td) / "ReadingMemory")

        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(PORT)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        console_errors: list[str] = []
        page_errors: list[str] = []

        try:
            wait_for_server(BASE_URL)
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome")

                # ==================== 1. DESKTOP 1440x960 ====================
                page = browser.new_page(viewport={"width": 1440, "height": 960})
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(BASE_URL, wait_until="networkidle")
                page.wait_for_selector(".book", timeout=25000)

                # Open Reinforcement Learning from Human Feedback -> Chapter 2 (Page 5)
                rlhf_btn = page.locator(".book", has_text="Reinforcement Learning").first
                rlhf_btn.click()
                page.wait_for_selector("dialog[open] [data-pick-ch]", timeout=10000)
                page.locator("dialog[open] [data-pick-ch]", has_text="Training Overview").click()

                page.wait_for_selector(".page-sheet", timeout=15000)
                page.wait_for_function(
                    "document.querySelector('.page-sheet')?.complete && document.querySelector('.page-sheet')?.naturalWidth > 0"
                )
                page.wait_for_selector("aside.recap p:not(.recap-loading)", timeout=25000)
                page.wait_for_selector(".para-hit.is-crux", timeout=15000)
                # Park cursor in top-left corner so untouched screenshot has zero hover tint
                page.mouse.move(8, 8)
                page.wait_for_timeout(350)

                assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth"), "Desktop horizontal overflow"
                assert page.locator(".highlight.reader-hl").count() == 0, "Untouched page must have ZERO pre-highlights"
                assert page.locator(".para-hit.is-crux").count() == 1, "Expected exactly 1 crux tick on RLHF p.5"

                untouched_path = CAP_DIR / "bilingual_margin_untouched_desktop.png"
                page.screenshot(path=str(untouched_path))

                # Select Hindi in #langSel — printed PDF must remain visible!
                page.select_option("#langSel", "hi-IN")
                page.wait_for_timeout(200)
                assert page.locator("div.page .page-sheet").is_visible(), "Original PDF must remain visible when selecting hi-IN"

                # Click the single crux paragraph -> amber highlight + unfolded Hindi margin in left aside.recap
                page.locator(".para-hit.is-crux").click()
                page.wait_for_selector("aside.recap.unfold-aside .unfold-trans", timeout=30000)
                page.wait_for_selector("aside.recap.unfold-aside .unfold-gloss", timeout=10000)
                page.mouse.move(8, 8)
                page.wait_for_timeout(350)

                assert page.locator(".highlight.reader-hl").count() == 1, "Expected exactly 1 amber highlight on clicked paragraph"
                aside_txt = page.locator("aside.recap.unfold-aside").inner_text()
                assert "हिन्दी" in aside_txt, f"Expected Hindi margin heading, got: {aside_txt}"
                assert "[[" not in aside_txt and "]]" not in aside_txt, f"Unrestored token leaked into UI: {aside_txt}"
                foot_box = page.locator("aside.recap.unfold-aside #closeUnfoldBtn").bounding_box()
                assert foot_box and foot_box["y"] + foot_box["height"] <= 955, f"Return to text clipped below 960px fold: {foot_box}"

                unfolded_desktop_path = CAP_DIR / "bilingual_margin_unfolded_desktop.png"
                page.screenshot(path=str(unfolded_desktop_path))

                # Verify reversible 1-click Return to text restores unmarked page & Previously recap
                page.click("#closeUnfoldBtn")
                page.wait_for_timeout(200)
                assert page.locator(".highlight.reader-hl").count() == 0, "Return to text must clear highlight"
                assert "Previously" in page.locator("aside.recap h2").inner_text()

                # Verify Clean Text page-specific translation updates when flipping Page 5 -> Page 6
                page.click("#toggleCleanBtn")
                page.wait_for_selector("article.prose .prose-para", timeout=30000)
                p5_clean_hi = page.locator("article.prose").inner_text()
                page.click("#nextPgBtn")
                page.wait_for_function(
                    """(prevTxt) => {
                        const el = document.querySelector('article.prose');
                        if (!el) return false;
                        const t = el.innerText.trim();
                        return t.length > 40 && !t.startsWith('Translating page') && t !== prevTxt;
                    }""",
                    arg=p5_clean_hi,
                    timeout=30000,
                )
                p6_clean_hi = page.locator("article.prose").inner_text()
                assert p5_clean_hi != p6_clean_hi, "Clean text translation stayed frozen across page flip!"

                # ==================== 2. MOBILE 390x844 ====================
                mob = browser.new_page(viewport={"width": 390, "height": 844})
                mob.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                mob.on("pageerror", lambda err: page_errors.append(str(err)))

                mob.goto(BASE_URL, wait_until="networkidle")
                mob.wait_for_selector(".book", timeout=20000)
                mob.locator(".book", has_text="Reinforcement Learning").first.click()
                mob.wait_for_selector("dialog[open] [data-pick-ch]", timeout=10000)
                mob.locator("dialog[open] [data-pick-ch]", has_text="Training Overview").click()

                # Switch mobile reader to Original PDF view on RLHF Page 5
                mob.wait_for_selector("#toggleCleanBtn", timeout=10000)
                if mob.locator("article.prose").count() > 0:
                    mob.click("#toggleCleanBtn")
                mob.wait_for_selector(".page-sheet", timeout=10000)
                if not mob.locator("#prevPgBtn").is_disabled():
                    mob.click("#prevPgBtn")
                mob.wait_for_function(
                    "document.querySelector('.page-sheet')?.complete && document.querySelector('.page-sheet')?.naturalWidth > 0"
                )
                mob.wait_for_selector(".para-hit", timeout=15000)
                mob.select_option("#langSel", "hi-IN")
                mob.locator(".para-hit").last.click()
                mob.wait_for_selector("#unfoldMobileCard .unfold-trans", timeout=30000)
                mob.wait_for_timeout(350)

                assert not mob.evaluate("document.documentElement.scrollWidth > window.innerWidth"), "Mobile horizontal overflow"
                assert mob.locator("#closeUnfoldMobBtn").is_visible(), "Mobile Close button must be visible beneath page card"
                header_overlap = mob.evaluate(
                    """() => {
                        const back = document.querySelector('#readerBackBtn').getBoundingClientRect();
                        const pager = document.querySelector('.pager').getBoundingClientRect();
                        return back.right > pager.left + 1;
                    }"""
                )
                assert not header_overlap, "Mobile toolbar back button overlapped pager!"
                geom = mob.evaluate(
                    """() => {
                        const pg = document.querySelector('div.page').getBoundingClientRect();
                        const card = document.querySelector('#unfoldMobileCard').getBoundingClientRect();
                        return { pageBottom: pg.bottom, cardTop: card.top };
                    }"""
                )
                assert geom["cardTop"] >= geom["pageBottom"] - 2, f"Expected mobile unfold card beneath page card: {geom}"

                # Frame both the amber-highlighted paragraph on the PDF card and the unfolded card beneath
                mob.evaluate(
                    """() => {
                        const hl = document.querySelector('.highlight.reader-hl');
                        if (hl) {
                            const r = hl.getBoundingClientRect();
                            window.scrollBy(0, r.top - 78);
                        }
                    }"""
                )
                mob.wait_for_timeout(250)
                unfolded_mobile_path = CAP_DIR / "bilingual_margin_unfolded_mobile.png"
                mob.screenshot(path=str(unfolded_mobile_path))

                browser.close()

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"
            print(
                "Playwright Bilingual Margin E2E PASSED (0 console errors, 0 page errors).\n"
                f"  - {untouched_path}\n"
                f"  - {unfolded_desktop_path}\n"
                f"  - {unfolded_mobile_path}"
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
