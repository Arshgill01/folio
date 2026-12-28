"""Unified live Playwright E2E & visual capture suite for Folio v7 (WT1 + WT2 + WT3 integrated)."""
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
CAP_DIR = ROOT / ".ui_captures"
SECRET_FILE = Path("/Users/arshdeepsingh/.t3/userdata/secrets/files/01394b23f849061b50134c97da061e88")


def _load_key() -> str:
    k = os.environ.get("SARVAM_API_KEY", "").strip()
    if k:
        return k
    if SECRET_FILE.is_file():
        return SECRET_FILE.read_text(encoding="utf-8").strip()
    raise RuntimeError("SARVAM_API_KEY missing.")


def main() -> None:
    CAP_DIR.mkdir(parents=True, exist_ok=True)
    key = _load_key()
    port = 8767
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as td:
        env = {
            **os.environ,
            "SARVAM_API_KEY": key,
            "FOLIO_DATA_DIR": str(Path(td) / "data"),
            "FOLIO_MEMORY_DIR": str(Path(td) / "memory"),
            "FOLIO_PUBLIC_MODE": "1",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                try:
                    if httpx.get(f"{base}/api/health", timeout=2.0).status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("Folio server did not start.")

            console_errors: list[str] = []
            page_errors: list[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome")

                # ---------- DESKTOP 1440x960 ----------
                ctx = browser.new_context(viewport={"width": 1440, "height": 960}, device_scale_factor=2)
                page = ctx.new_page()
                page.on("console", lambda m: console_errors.append(f"desktop:{m.text}") if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(f"desktop:{e}"))

                def _log_api(r):
                    if "/api/recall" in r.url or "/challenge" in r.url:
                        try:
                            j = r.json()
                            print(f"API {r.status} {r.url} -> keys={list(j.keys())} missed={len(j.get('missed',[]))} echo={bool(j.get('echo'))} timings={j.get('timings')}")
                        except Exception:
                            print(f"API {r.status} {r.url}")
                page.on("response", _log_api)
                page.goto(base, wait_until="networkidle")
                page.wait_for_selector("section.hero h1")
                page.screenshot(path=str(CAP_DIR / "v7_1_shelf_desktop.png"))
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # Open RLHF -> Chapter 2 (Training Overview & Reward Hacking, p.5)
                page.locator("button.book", has_text="Reinforcement Learning").click()
                page.wait_for_selector("dialog[open]")
                page.locator("dialog button.choice", has_text="Reward Hacking").click()
                page.wait_for_selector("img.page-sheet")
                page.wait_for_selector(".para-hit.is-crux", timeout=15000)
                page.wait_for_selector("aside.recap p:not(.recap-loading)", timeout=20000)
                page.mouse.move(10, 10)
                page.wait_for_timeout(150)
                page.screenshot(path=str(CAP_DIR / "v7_2_reader_crux_desktop.png"))

                # Switch to Hindi and click the Prism crux paragraph on the printed PDF
                page.select_option("#langSel", "hi-IN")
                page.locator(".para-hit.is-crux").click()
                page.wait_for_selector("aside.unfold-aside .unfold-trans", timeout=25000)
                page.screenshot(path=str(CAP_DIR / "v7_3_reader_unfolded_hi_desktop.png"))

                # Return to English & open Recall
                page.select_option("#langSel", "en-IN")
                page.click("#openRecallBtn")
                page.wait_for_selector("#recallText")
                page.fill(
                    "#recallText",
                    "RLHF uses pairwise human preferences to train a reward model, and Goodhart's law means optimizing an imperfect proxy reward causes reward hacking.",
                )
                page.click("#checkRecallBtn")
                page.wait_for_selector("section.note h1", timeout=30000)
                page.wait_for_selector("#evidencePane img.clip-img", timeout=10000)
                page.wait_for_timeout(400)
                page.screenshot(path=str(CAP_DIR / "v7_4_recall_combined_desktop.png"))
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                has_echo = page.locator("#shelfEchoBtn").count() > 0
                print(f"Desktop View 3B: has_echo={has_echo}, has_challenge={page.locator('#challengeBtn').count() > 0}")
                if has_echo:
                    page.click("#shelfEchoBtn")
                    page.wait_for_timeout(450)
                    page.screenshot(path=str(CAP_DIR / "v7_5_recall_echo_bookB_desktop.png"))

                # Trigger The Second Thought from View 3B
                page.click("#challengeBtn")
                page.wait_for_selector("section.pad.second h1", timeout=25000)
                page.screenshot(path=str(CAP_DIR / "v7_6_second_thought_prompt_desktop.png"))

                # Submit strong transfer answer
                page.fill(
                    "#recallText",
                    "Stop chasing the rising proxy score when real-world quality has stalled. Check real outcomes directly and add a constraint against gaming the metric.",
                )
                page.click("#checkRecallBtn")
                page.wait_for_selector("section.note.delta h1", timeout=30000)
                page.wait_for_timeout(400)
                page.screenshot(path=str(CAP_DIR / "v7_7_second_thought_result_desktop.png"))
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # Click Continue reading -> verify returnToReader works with 0 errors
                page.click("#continueBtn")
                page.wait_for_selector("img.page-sheet", timeout=10000)

                # ---------- MOBILE 390x844 (same session cookies so Notes/Recall exist!) ----------
                cookies = ctx.cookies()
                mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
                mctx.add_cookies(cookies)
                mp = mctx.new_page()
                mp.on("console", lambda m: console_errors.append(f"mobile:{m.text}") if m.type == "error" else None)
                mp.on("pageerror", lambda e: page_errors.append(f"mobile:{e}"))

                mp.goto(base, wait_until="networkidle")
                mp.wait_for_selector("section.hero h1")
                assert mp.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # Open RLHF Ch 2 in Original PDF on mobile, switch to Hindi, click crux
                mp.locator("button.book", has_text="Reinforcement Learning").click()
                mp.wait_for_selector("dialog[open]")
                mp.locator("dialog button.choice", has_text="Reward Hacking").click()
                mp.wait_for_selector("#toggleCleanBtn")
                # Mobile defaults to Clean text; switch to Original PDF to test PDF tap + mobile unfold card
                if mp.locator("article.prose").count() > 0:
                    mp.click("#toggleCleanBtn")
                mp.wait_for_selector(".para-hit", timeout=15000)
                mp.select_option("#langSel", "hi-IN")
                crux = mp.locator(".para-hit.is-crux")
                (crux.first if crux.count() else mp.locator(".para-hit").nth(1)).click()
                mp.wait_for_selector("#unfoldMobileCard .unfold-trans", timeout=25000)
                mp.wait_for_timeout(250)
                mp.screenshot(path=str(CAP_DIR / "v7_8_reader_unfolded_hi_mobile.png"))
                assert mp.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # Open saved note on mobile to capture combined View 3B (Second Thought + Across your shelf)
                mp.click("#readerBackBtn")
                mp.wait_for_selector("#navNotesBtn")
                mp.click("#navNotesBtn")
                mp.wait_for_selector("dialog[open] button.choice")
                mp.locator("dialog button.choice").first.click()
                mp.wait_for_selector("section.note h1", timeout=10000)
                mp.wait_for_timeout(350)
                mp.screenshot(path=str(CAP_DIR / "v7_9_recall_combined_mobile.png"), full_page=True)
                assert mp.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                browser.close()

            print(f"CONSOLE_ERRORS={len(console_errors)} PAGE_ERRORS={len(page_errors)}")
            for e in console_errors + page_errors:
                print("ERR:", e)
            assert not console_errors and not page_errors
            print("UNIFIED V7 LIVE E2E PASSED!")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    main()
