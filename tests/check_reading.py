"""Check a complete reading and return visit in a fresh public session."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from check_ui import ROOT, CAP_DIR, wait_for_server


def verify(url, width, height):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("response", lambda r: errors.append((r.url, r.status)) if r.status >= 400 else None)

        def capture(name):
            page.wait_for_timeout(220)
            page.screenshot(path=str(CAP_DIR / f"read-{width}-{name}.png"))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
            assert not errors, errors

        page.goto(url)
        page.wait_for_selector("#heroPlan")
        capture("shelf")
        page.click("#heroPlan")
        page.click('[data-minutes="5"]')
        page.wait_for_selector("#startPlan:enabled")
        capture("plan")
        page.click("#savePlan")
        with page.expect_download() as download:
            page.click("#calendar")
            page.check("#dailyRead")
            page.click("#calendarForm button")
        assert "SUMMARY:Read with Folio" in Path(download.value.path()).read_text()
        assert "RRULE:FREQ=DAILY;COUNT=4" in Path(download.value.path()).read_text()
        page.click("#startSaved")
        page.wait_for_selector(".para-hit, .prose-para")
        capture("reader")
        page.click("#appearance")
        page.click('dialog [data-theme="night"]')
        page.click("#applyType")
        if page.locator(".page-sheet").count():
            page.click("#toggleCleanBtn")
        page.wait_for_selector(".prose-para")
        capture("night")
        page.locator(".prose-para").first.click()
        page.locator("[data-bookmark]:visible").first.click()
        page.get_by_text("Remove bookmark", exact=True).first.wait_for(state="attached")
        page.click("#readerBackBtn")
        # Simulate the temporary hosted instance recycling between visits.
        page.context.clear_cookies()
        page.reload(wait_until="networkidle")
        page.click("#memoryLink")
        capture("bookmark")
        page.click("#sourceMark")
        page.wait_for_selector(".reader-hl")
        page.click("#readerBackBtn")
        page.click("#heroReadBtn")
        page.click("#nextPgBtn")
        page.click("#readerBackBtn")
        page.wait_for_selector("#heroReadBtn:has-text('Continue')")
        capture("resume")
        page.click("#heroReadBtn")
        while page.locator("#bottomNextBtn").count():
            page.click("#bottomNextBtn")
        page.click("#finishReading")
        page.wait_for_selector("#readingEnd")
        capture("end")
        page.click("#undoFinish")
        page.click("#finishReading")
        page.click("#nextChapter")
        page.wait_for_selector(".reader-caption:has-text('Chapter 2')")
        assert "Chapter 2" in page.inner_text(".reader-caption")
        page.click("#readerBackBtn")
        page.wait_for_selector(".progress-label")
        page.context.clear_cookies()
        page.reload(wait_until="networkidle")
        page.wait_for_selector(".progress-label")
        page.wait_for_selector("#memoryLink")
        if width == 1440:
            page.evaluate("localStorage.clear()")
            page.context.clear_cookies()
            page.reload(wait_until="networkidle")
            page.fill("#moodInput", "I have 1 minute for a ferry story")
            page.press("#moodInput", "Enter")
            page.wait_for_selector(".hero.matched #heroReadBtn:has-text('Read to p. 3')")
            capture("short")
            page.click("#heroReadBtn")
            page.click("#finishReading")
            page.click("#finishedHome")
            page.wait_for_selector("#heroReadBtn:has-text('Continue · p. 4')")
            page.click("#heroReadBtn")
            page.click("#tomorrowSkip")  # Folio's question comes before the next page.
            page.click("#finishReading")
            page.click("#endRecall")
            page.fill("#recallText", "Babu was delighted when the boy asked him to go slowly.")
            with page.expect_response("**/api/recall") as response:
                page.click("#checkRecallBtn")
            result = response.value.json()
            assert result["start_page"] == result["end_page"] == 4
            assert page.inner_text(".missed q") == result["missed"][0]["quote"]
            page.click("#readNext")
            page.wait_for_selector(".reader-caption:has-text('Chapter 2')")
            page.click("#readerBackBtn")
            page.wait_for_selector(".progress-label")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    CAP_DIR.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, FOLIO_PUBLIC_MODE="1", SARVAM_API_KEY="",
                   FOLIO_DATA_DIR=tmp + "/data", FOLIO_MEMORY_DIR=tmp + "/notes")
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", "8775"],
                                cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
        try:
            wait_for_server("http://127.0.0.1:8775")
            for size in [(1440, 960), (390, 844), (320, 660)]:
                verify("http://127.0.0.1:8775", *size)
                print("Passed", size)
        finally:
            proc.terminate()
            proc.wait()
