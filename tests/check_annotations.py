"""Check highlights, notes and the notebook in a real browser."""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from check_ui import CAP_DIR, ROOT, wait_for_server

# Select words inside one paragraph, or from one paragraph into the next.
SELECT = """([from, start, to, end]) => {
  const p = document.querySelectorAll('.prose-para'), r = document.createRange();
  r.setStart(p[from].firstChild, start);
  r.setEnd(p[to].firstChild, end);
  getSelection().removeAllRanges();
  getSelection().addRange(r);
  return r.toString();
}"""
PAINTED = "name => [...(CSS.highlights.get('folio-' + name) || [])].map(r => r.toString())"
SAVED = "async () => (await (await fetch(`/api/books/${state.reader.book.id}/annotations`)).json()).annotations"


def verify(url, width, height):
    phone = width < 681
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        ctx = browser.new_context(viewport={"width": width, "height": height}, has_touch=phone, is_mobile=phone)
        page = ctx.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def capture(name):
            page.wait_for_timeout(250)
            page.screenshot(path=str(CAP_DIR / f"notes-{width}-{name}.png"))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
            assert not errors, errors

        def saved(n):
            page.wait_for_function(f"async () => (await ({SAVED})()).length === {n}")
            return page.evaluate(SAVED)

        page.goto(url)
        page.wait_for_selector("#heroReadBtn")
        page.evaluate("keepLocal('clean', true)")
        page.click("#heroReadBtn")
        page.wait_for_selector(".prose-para")
        page.wait_for_load_state("networkidle")

        # A colour saves the exact words. Emoji and Indic text must not shift offsets.
        words = page.evaluate(SELECT, [0, 4, 0, 30])
        page.wait_for_selector("#folioPop [data-color]")
        capture("select")
        page.click("#folioPop [data-color=sage]")
        assert saved(1)[0]["quote"] == words.strip()
        assert page.evaluate(PAINTED, "sage") == [words.strip()]
        page.click("#folioPop [data-act=note]")
        page.fill("#folioPop textarea", "Remember this 🌉 पुल")
        capture("write")

        # A failed save keeps the draft on screen.
        page.route("**/annotations/*", lambda r: r.abort())
        page.click("#folioPop [data-act=save]")
        page.wait_for_function("document.querySelector('#folioPop .folio-error')?.textContent")
        assert page.input_value("#folioPop textarea") == "Remember this 🌉 पुल"
        page.unroute("**/annotations/*")
        page.click("#folioPop [data-act=save]")
        page.wait_for_selector("#folioPop", state="hidden")
        assert saved(1)[0]["note"] == "Remember this 🌉 पुल"

        # Escape closes the popover and stays in the book. Arrows type, they don't turn pages.
        page.evaluate(SELECT, [1, 0, 1, 12])
        page.wait_for_selector("#folioPop [data-color]")
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.dataset.color") == "honey"
        at = page.evaluate("state.reader.page")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("Escape")
        assert page.evaluate("[state.view, state.reader.page]") == ["reader", at]
        assert page.is_hidden("#folioPop")

        # A selection across paragraphs keeps one highlight in each, in order.
        page.evaluate(SELECT, [1, 5, 2, 20])
        page.wait_for_selector("#folioPop [data-color]")
        page.click("#folioPop [data-color=rose]")
        for color in ("sky", "honey", "sky"):
            page.click(f"#folioPop [data-color={color}]")
        page.wait_for_function(f"async () => (await ({SAVED})()).map(a => a.color).join() === 'sage,sky,sky'")
        page.keyboard.press("Escape")

        # Pressing a highlight opens it without unfolding the paragraph.
        spot = page.evaluate("""() => { const b = [...CSS.highlights.get('folio-sage')][0].getClientRects()[0];
          return [b.x + b.width / 2, b.y + b.height / 2]; }""")
        page.touchscreen.tap(*spot) if phone else page.mouse.click(*spot)
        page.wait_for_selector("#folioPop .folio-note-text")
        assert page.evaluate("state.reader.selectedBlockIdx") is None
        capture("open")
        page.click("#folioPop [data-act=remove]")
        saved(2)
        page.click("#folioPop [data-act=undo]")
        assert any(a["note"] == "Remember this 🌉 पुल" for a in saved(3))

        # Turning the page saves a note in progress.
        page.evaluate(SELECT, [3, 0, 3, 15])
        page.click("#folioPop [data-act=note]")
        page.fill("#folioPop textarea", "Half a thought")
        page.evaluate("changeReaderPage(state.reader.page + 1)")
        assert any(a["note"] == "Half a thought" and a["page"] == at for a in saved(4))
        page.evaluate("changeReaderPage(state.reader.page - 1)")

        # A translated line keeps its source text.
        page.wait_for_selector(".prose-para")
        page.evaluate("""() => { const r = state.reader; state.readLang = 'hi-IN';
          r.translations[translationCacheKey(r.chapter.id, r.page, 'hi-IN')] =
            r.pageBlocks[r.page].blocks.map((b, i) => 'अनुवादित अनुच्छेद ' + i).join('\\n\\n'); render(); }""")
        page.evaluate(SELECT, [3, 0, 3, 9])
        page.wait_for_selector("#folioPop .folio-context")
        assert "original paragraph" in page.inner_text("#folioPop")
        page.click("#folioPop [data-color=honey]")
        source = page.evaluate("state.reader.pageBlocks[state.reader.page].blocks[3].text")
        assert source in [a["quote"] for a in saved(5)]
        capture("translated")
        page.keyboard.press("Escape")
        page.evaluate("state.readLang = 'en-IN'")

        # The PDF shows the same marks and has its own controls beside the bookmark.
        page.evaluate("state.reader.clean = false; render()")
        page.wait_for_function("document.querySelectorAll('.folio-mark').length === 4")
        page.locator(".para-hit").first.click()
        box = page.locator(".folio-passage:visible")
        box.locator("[data-color=rose]").click()
        saved(6)
        assert page.get_attribute(".folio-mark.focus", "data-color") == "rose"
        box.locator("[data-key=note]").click()
        page.fill("#folioPop textarea", "From the page itself")
        page.keyboard.press("Control+Enter")
        box.get_by_text("From the page itself").wait_for()
        capture("pdf")

        # The notebook returns to the page without moving the reader's place.
        place = page.evaluate("async () => (await api('/api/library')).books.map(b => b.resume_page)")
        page.click("#openNotebook")
        page.wait_for_selector(".folio-entry")
        assert page.locator(".folio-entry").count() == 6
        capture("notebook")
        for kind, magic in (("pdf", b"%PDF"), ("md", b"---")):
            with page.expect_download() as download:
                page.click(f"[data-edition={kind}]")
            assert Path(download.value.path()).read_bytes().startswith(magic)
            assert re.search(rf"\.{kind}$", download.value.suggested_filename)
        page.click("[data-filter=notes]")
        assert page.locator(".folio-entry:visible").count() == 3
        page.click("[data-filter=all]")
        row = page.locator(".folio-entry").nth(1)
        row.locator("[data-act=edit]").click()
        row.locator("textarea").fill("Closed before saving")
        page.click("#dlgCloseBtn")
        page.wait_for_function(f"async () => (await ({SAVED})()).some(a => a.note === 'Closed before saving')")
        page.click("#openNotebook")
        page.locator(".folio-jump").last.click()
        page.wait_for_selector(".reader-caption:has-text('From your notebook')")
        page.wait_for_selector(".folio-mark.focus")
        assert page.evaluate("async () => (await api('/api/library')).books.map(b => b.resume_page)") == place
        capture("jump")
        page.evaluate("keepLocal('theme', 'night'); state.reader.clean = true; render(); fetchReflow()")
        page.wait_for_selector(".prose-para")
        capture("night")
        assert not errors, errors
        browser.close()


def main():
    url = "http://127.0.0.1:8779"
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, FOLIO_PUBLIC_MODE="1", SARVAM_API_KEY="",
                   FOLIO_DATA_DIR=tmp + "/data", FOLIO_MEMORY_DIR=tmp + "/notes")
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", "8779", "--log-level", "warning"],
                                  cwd=ROOT, env=env)
        runs = {}
        try:
            wait_for_server(url)
            # Each browser is its own visitor, so the three sizes can run side by side.
            for size in ("1440x960", "390x844", "320x660"):
                runs[size] = subprocess.Popen([sys.executable, __file__, url, *size.split("x")])
            failed = [size for size, run in runs.items() if run.wait(timeout=90)]
        finally:
            for proc in [*runs.values(), server]:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()
    assert not failed, failed


if __name__ == "__main__":
    CAP_DIR.mkdir(exist_ok=True)
    if len(sys.argv) == 4:
        verify(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
        print("Passed", sys.argv[2:])
    else:
        main()
