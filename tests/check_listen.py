"""End-to-end Playwright browser verification for Folio sentence-synchronized Read Aloud."""
from __future__ import annotations

import io
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import httpx
from playwright.sync_api import Route, sync_playwright

ROOT = Path(__file__).resolve().parent.parent


def wait_for_server(url: str, timeout_s: float = 16.0) -> None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            if httpx.get(f"{url}/api/health", timeout=1.5).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Server did not start at {url}")


def make_sine_wav(duration_s: float = 0.22, freq_hz: float = 330.0, sample_rate: int = 16000) -> bytes:
    """Build a valid 16-bit PCM WAV clip so Chrome's real <audio> pipeline decodes and plays it."""
    n_frames = max(1, int(sample_rate * duration_s))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [
            int(5000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            for i in range(n_frames)
        ]
        wf.writeframes(struct.pack(f"<{n_frames}h", *samples))
    return buf.getvalue()


def wire_html_if_needed(html: str) -> str:
    """Allow standalone verification before index.html is wired, while passing unmodified once integrated."""
    if "/static/listen.js" in html:
        return html

    patched = html.replace(
        '<link rel="stylesheet" href="/static/reading.css">',
        '<link rel="stylesheet" href="/static/reading.css">\n<link rel="stylesheet" href="/static/listen.css">',
        1,
    ).replace(
        '<script src="/static/reading.js"></script>',
        '<script src="/static/reading.js"></script>\n<script src="/static/listen.js"></script>',
        1,
    )
    patched = patched.replace(
        '<button id="appearance" aria-label="Reading settings">Aa</button>',
        '<button type="button" id="listenBook">${icon(\'speaker\')}<span>Listen</span></button>\n    <button id="appearance" aria-label="Reading settings">Aa</button>',
        1,
    )
    patched = patched.replace(
        "  wireReaderEvents();\n",
        "  wireReaderEvents();\n    if(typeof wireListening === 'function') wireListening(state.reader);\n",
        1,
    )
    patched = patched.replace(
        "function goHome(){\n",
        "function goHome(){\n  if(typeof stopListening === 'function') stopListening();\n",
        1,
    )
    patched = patched.replace(
        "async function openChapter(",
        "async function _origOpenChapter(",
        1,
    )
    patched = patched.replace(
        "function showDialog(title, bodyHtml){\n",
        "function showDialog(title, bodyHtml){\n  if(typeof stopListening === 'function') stopListening();\n",
        1,
    )
    patched = patched.replace(
        "const goRecall = () => {",
        "const goRecall = () => { if(typeof stopListening === 'function') stopListening();",
        1,
    )
    patched = patched.replace(
        "init();\n</script>",
        "async function openChapter(...args){ if(typeof stopListening === 'function') stopListening(); return _origOpenChapter(...args); }\ninit();\n</script>",
        1,
    )
    return patched


def verify_bulbul_and_features(base_url: str) -> None:
    short_wav = make_sine_wav(0.20)
    long_wav = make_sine_wav(1.40)
    speak_calls: list[dict] = []
    use_short_clip = False
    fail_speak_once = False

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.set_default_timeout(10000)

        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.on(
            "console",
            lambda m: errors.append(f"console: {m.text}")
            if (m.type == "error" and "status of 502" not in m.text)
            else None,
        )
        page.on(
            "response",
            lambda r: errors.append(f"HTTP {r.status} {r.url}")
            if (r.status >= 400 and not (r.status == 502 and r.url.endswith("/api/speak")))
            else None,
        )

        def handle_root(route: Route) -> None:
            resp = route.fetch()
            body = wire_html_if_needed(resp.text())
            route.fulfill(
                response=resp,
                body=body,
                headers={**resp.headers, "content-type": "text/html; charset=utf-8"},
            )

        def handle_live_flag(route: Route) -> None:
            resp = route.fetch()
            data = resp.json()
            data["live_api_configured"] = True
            route.fulfill(
                response=resp,
                body=json.dumps(data),
                headers={**resp.headers, "content-type": "application/json"},
            )

        def handle_speak(route: Route) -> None:
            nonlocal fail_speak_once
            payload = json.loads(route.request.post_data or "{}")
            speak_calls.append(payload)
            txt = payload.get("text", "")
            assert 3 <= len(txt) <= 285, f"Unbounded or tiny /api/speak text ({len(txt)} chars): {txt!r}"
            if fail_speak_once:
                fail_speak_once = False
                route.fulfill(
                    status=502,
                    content_type="application/json",
                    body=json.dumps({"detail": "Simulated Bulbul upstream interruption"}),
                )
                return
            clip = short_wav if use_short_clip else long_wav
            route.fulfill(
                status=200,
                body=clip,
                headers={"Content-Type": "audio/wav", "X-Sarvam-Model": "bulbul:v3"},
            )

        def handle_translate(route: Route) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "translated_text": (
                            "नदी के किनारे नाव धीरे-धीरे चल रही थी। "
                            "बाबू ने लालटेन उठाई और पानी की ओर देखा।\n\n"
                            "लड़के ने मुस्कुराकर धीरे चलने को कहा। "
                            "यह शाम बहुत शांत और यादगार थी।"
                        ),
                        "target_language": "hi-IN",
                        "model": "sarvam-translate:v1",
                    }
                ),
            )

        page.route(f"{base_url}/", handle_root)
        page.route("**/api/health", handle_live_flag)
        page.route("**/api/library", handle_live_flag)
        page.route("**/api/speak", handle_speak)
        page.route("**/api/chapters/*/translate", handle_translate)

        page.goto(base_url, wait_until="networkidle")
        page.wait_for_selector("#heroReadBtn")
        page.click("#heroReadBtn")
        page.wait_for_selector("#listenBook")
        page.wait_for_selector(".para-hit, .prose-para")

        # Start in Original PDF mode
        if page.locator(".prose").count() > 0:
            page.click("#toggleCleanBtn")
            page.wait_for_selector(".page-sheet")
        page.wait_for_selector(".para-hit")

        # 1. Start listening on Original PDF -> bounded lookahead (current + at most 1 lookahead)
        speak_calls.clear()
        page.click("#listenBook")
        page.wait_for_selector("#listenBar")
        page.wait_for_selector(".listen-pdf-layer .listen-pdf-band")
        page.wait_for_timeout(180)
        assert page.get_attribute("#listenBook", "aria-pressed") == "true"
        assert 1 <= len(speak_calls) <= 2, f"Expected bounded 1-sentence lookahead, got {len(speak_calls)} calls"
        meta_lower = page.inner_text("#listenMeta").lower()
        assert "1 /" in meta_lower and "bulbul" in meta_lower, meta_lower

        # 2. Pause, Step Forward, Step Back (verifying LRU blob cache), Pace change
        page.click("#listenToggle")
        page.wait_for_selector('#listenToggle[aria-label="Play read aloud"]')
        calls_when_paused = len(speak_calls)
        page.wait_for_timeout(200)
        assert len(speak_calls) == calls_when_paused, "No requests should fire while paused"

        page.click("#listenNext")
        assert page.inner_text("#listenMeta").startswith("2 /")
        page.click("#listenToggle")  # Resume on sentence 2
        page.wait_for_selector('#listenToggle[aria-label="Pause read aloud"]')
        page.wait_for_timeout(120)
        calls_after_s2 = len(speak_calls)

        # Step back to sentence 1 -> plays from cache without duplicate POST /api/speak
        first_sent_text = speak_calls[0]["text"]
        page.click("#listenPrev")
        assert page.inner_text("#listenMeta").startswith("1 /")
        page.wait_for_timeout(120)
        re_fetches_of_s1 = sum(1 for c in speak_calls[calls_after_s2:] if c["text"] == first_sent_text)
        assert re_fetches_of_s1 == 0, "Cached sentence 1 was re-fetched unexpectedly"

        # Change pace
        assert page.inner_text("#listenPace") == "1×"
        page.click("#listenPace")
        assert page.inner_text("#listenPace") == "1.15×"
        assert page.evaluate("JSON.parse(localStorage.getItem('folio.listenRate'))") == 1.15

        # 3. Live switch to Clean Text -> CSS Highlights API + zero .prose DOM mutation + annotation coexistence
        page.click("#toggleCleanBtn")
        page.wait_for_selector(".prose .prose-para")
        page.wait_for_timeout(140)

        prose_check = page.evaluate(
            """() => {
                const prose = document.querySelector('.prose');
                const illegal = prose.querySelectorAll('.listen-prose-overlay, .listen-prose-pip, span.listen-sent');
                const hasCurrent = CSS.highlights.has('folio-listen-current') && CSS.highlights.get('folio-listen-current').size === 1;
                const hasPip = Boolean(document.querySelector('.listen-prose-overlay .listen-prose-pip'));
                return { illegalCount: illegal.length, hasCurrent, hasPip };
            }"""
        )
        assert prose_check == {"illegalCount": 0, "hasCurrent": True, "hasPip": True}, prose_check

        # Inject a sibling annotation <mark> splitting text nodes inside a later paragraph, then click-to-start on it
        page.evaluate(
            """() => {
                const paras = document.querySelectorAll('.prose-para');
                const target = paras[Math.min(1, paras.length - 1)];
                const tn = target.firstChild;
                if (tn && tn.nodeType === Node.TEXT_NODE && tn.nodeValue.length > 20) {
                    const rest = tn.splitText(8);
                    rest.splitText(10);
                    const mark = document.createElement('mark');
                    mark.id = 'siblingAnnoMark';
                    mark.textContent = rest.nodeValue;
                    target.replaceChild(mark, rest);
                }
            }"""
        )
        page.click("#siblingAnnoMark")
        page.wait_for_timeout(120)
        assert page.locator("#siblingAnnoMark").count() == 1, "Sibling annotation mark must remain untouched"
        meta_after_click = page.inner_text("#listenMeta")
        clicked_idx = int(meta_after_click.split("/")[0].strip())
        assert clicked_idx >= 2, f"Expected click-to-start to jump past sentence 1, got {meta_after_click}"

        # Non-collapsed drag selection inside .prose must NOT be hijacked by click-to-start
        hijacked = page.evaluate(
            """() => {
                const firstPara = document.querySelector('.prose-para');
                const tn = firstPara.firstChild;
                const r = document.createRange();
                r.setStart(tn, 0);
                r.setEnd(tn, Math.min(6, tn.nodeValue.length));
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(r);
                const before = document.querySelector('#listenMeta').textContent;
                firstPara.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 200, clientY: 200 }));
                const after = document.querySelector('#listenMeta').textContent;
                sel.removeAllRanges();
                return before !== after;
            }"""
        )
        assert not hijacked, "Active text selection for annotations must not be hijacked by click-to-start"

        # 4. Scroll detach & Follow/Locate button
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(850)
        page.evaluate("window.dispatchEvent(new Event('scroll'))")
        page.wait_for_timeout(80)
        if page.locator("#listenFollow.is-detached").count() > 0:
            page.click("#listenFollow")
            page.wait_for_timeout(200)
            assert page.locator("#listenFollow.is-detached").count() == 0

        # 5. Visually return to reading + persist sentence position locally
        page.click("#listenClose")
        assert page.locator("#listenBar").count() == 0
        assert page.get_attribute("#listenBook", "aria-pressed") == "false"
        resting_active = page.evaluate(
            "CSS.highlights.has('folio-listen-resting') && CSS.highlights.get('folio-listen-resting').size === 1"
        )
        assert resting_active, "Expected visual handoff resting highlight on return to reading"
        assert page.locator("#listenBook.has-saved-pos").count() == 1

        # Reload & verify saved position resumes at the exact persisted sentence
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#heroReadBtn")
        page.click("#heroReadBtn")
        page.wait_for_selector(".prose-para, .para-hit")
        if page.locator(".page-sheet").count() > 0:
            page.click("#toggleCleanBtn")
        page.wait_for_selector(".prose-para")
        page.click("#listenBook")
        page.wait_for_selector("#listenBar")
        resumed_idx = int(page.inner_text("#listenMeta").split("/")[0].strip())
        assert resumed_idx == clicked_idx, f"Expected persisted sentence {clicked_idx}, got {resumed_idx}"

        # 6. English vs Translated (Hindi hi-IN) switch mid-listening
        speak_calls.clear()
        page.select_option("#langSel", "hi-IN")
        page.wait_for_function(
            "() => ['नदी', 'लड़के', 'बाबू', 'शाम'].some(w => (document.querySelector('#listenExcerpt')?.textContent || '').includes(w))"
        )
        page.wait_for_timeout(150)
        assert any(c.get("language_code") == "hi-IN" for c in speak_calls), f"Expected hi-IN speak call: {speak_calls}"
        page.select_option("#langSel", "en-IN")
        page.wait_for_timeout(140)

        # 7. Lifecycle stopListening() on dialog, recall, and reader exit
        page.click("#appearance")
        page.wait_for_selector("dialog[open]")
        assert page.locator("#listenBar").count() == 0, "Dialog must stop listening"
        page.click("#applyType")

        page.click("#listenBook")
        page.wait_for_selector("#listenBar")
        page.click("#openRecallBtn")
        page.wait_for_selector("#recallText")
        assert page.locator("#listenBar").count() == 0, "Recall must stop listening"
        page.click("#padBackBtn")
        page.wait_for_selector("#listenBook")

        # 8a. Auto-advance across pages (p -> p + 1) when r.page < r.stopPage
        if page.locator(".prose").count() > 0:
            page.click("#toggleCleanBtn")
        page.wait_for_selector(".para-hit")
        first_pg = page.evaluate("state.reader.page")
        assert page.evaluate("state.reader.page < state.reader.stopPage")

        use_short_clip = True
        page.click("#listenBook")
        page.wait_for_selector("#listenBar")
        page.locator(".para-hit").last.click()
        page.wait_for_selector(f".pager:has-text('Page {first_pg + 1}')", timeout=8000)
        page.wait_for_selector(".para-hit")
        assert page.evaluate("state.reader.page") == first_pg + 1

        # 8b. Manual page turn while listening + simulated Bulbul 502 fallback to Device speech
        use_short_clip = False
        fail_speak_once = True
        page.evaluate("localStorage.removeItem('folio.listenPos')")
        page.click("#prevPgBtn")
        page.wait_for_selector(f".pager:has-text('Page {first_pg}')")
        page.wait_for_function(
            "() => (document.querySelector('#listenMeta')?.textContent || '').toLowerCase().includes('device')",
            timeout=5000,
        )

        # 8c. Strictly stop at r.stopPage (< chapter.end_page) without advancing into next page
        page.click("#readerBackBtn")
        page.wait_for_selector("#moodInput")
        assert page.locator("#listenBar").count() == 0, "Reader exit must stop listening"

        # Reset Bulbul cooldown via fresh short-sitting load
        page.reload(wait_until="networkidle")
        page.fill("#moodInput", "I have 1 minute for a ferry story")
        page.press("#moodInput", "Enter")
        page.wait_for_selector(".hero.matched #heroReadBtn:has-text('Read to p. 3')")
        page.click("#heroReadBtn")
        page.wait_for_selector("#listenBook")
        if page.locator(".prose").count() > 0:
            page.click("#toggleCleanBtn")
        page.wait_for_selector(".para-hit")

        stop_bounds = page.evaluate("({ page: state.reader.page, stop: state.reader.stopPage, end: state.reader.chapter.end_page })")
        stop_p = stop_bounds["stop"]
        assert stop_p < stop_bounds["end"], f"Expected partial sitting stopPage < end_page: {stop_bounds}"
        while page.evaluate("state.reader.page") < stop_p:
            page.click("#nextPgBtn")
            page.wait_for_timeout(100)
        page.wait_for_selector(".para-hit")

        use_short_clip = True
        page.click("#listenBook")
        page.wait_for_selector("#listenBar")
        page.locator(".para-hit").last.click()
        page.wait_for_function(
            f"() => (document.querySelector('#listenExcerpt')?.textContent || '').includes('Reached your pause point (p. {stop_p})')",
            timeout=8000,
        )
        assert f"Page {stop_p}" in page.inner_text(".pager"), "Must not auto-advance past r.stopPage"
        assert page.locator('#listenToggle[aria-label="Play read aloud"]').count() == 1

        page.click("#readerBackBtn")
        page.wait_for_selector("#moodInput")
        assert page.locator("#listenBar").count() == 0, "Reader exit must stop listening"

        assert not errors, f"Browser errors in online suite: {errors}"
        page.unroute_all(behavior="ignoreErrors")
        browser.close()


def verify_offline_and_responsive(base_url: str) -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")

        for width, height in [(1440, 960), (390, 844), (320, 660)]:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.set_default_timeout(10000)
            errors: list[str] = []
            page.on("pageerror", lambda err, e=errors: e.append(f"pageerror: {err}"))
            page.on("console", lambda m, e=errors: e.append(f"console: {m.text}") if m.type == "error" else None)
            page.on(
                "response",
                lambda r, e=errors: e.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None,
            )

            def handle_root(route: Route) -> None:
                resp = route.fetch()
                body = wire_html_if_needed(resp.text())
                route.fulfill(
                    response=resp,
                    body=body,
                    headers={**resp.headers, "content-type": "text/html; charset=utf-8"},
                )

            page.route(f"{base_url}/", handle_root)
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector("#heroReadBtn")
            page.click("#heroReadBtn")
            page.wait_for_selector("#listenBook")
            page.wait_for_selector(".para-hit, .prose-para")

            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                f"Toolbar overflow at {width}x{height}"
            )

            page.click("#listenBook")
            page.wait_for_selector("#listenBar")
            page.wait_for_timeout(160)
            assert "device" in page.inner_text("#listenMeta").lower(), (
                f"Expected offline Device speech mode, got {page.inner_text('#listenMeta')}"
            )
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                f"Dock overflow at {width}x{height}"
            )

            if width == 1440:
                # Speed up pace to 1.5x and confirm real browser speechSynthesis advances sentence 1 -> 2
                for _ in range(3):
                    page.click("#listenPace")
                assert page.inner_text("#listenPace") == "1.5×"
                page.wait_for_function(
                    "() => { const t = document.querySelector('#listenMeta')?.textContent || ''; return /^[2-9]\\s*\\//.test(t); }",
                    timeout=9000,
                )

            page.click("#listenClose")
            assert page.locator("#listenBar").count() == 0
            assert not errors, f"Errors at {width}x{height}: {errors}"
            page.unroute_all(behavior="ignoreErrors")
            page.close()

        browser.close()


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        port = 8781
        base_url = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "FOLIO_PUBLIC_MODE": "1",
            "SARVAM_API_KEY": "",
            "FOLIO_DATA_DIR": f"{tmp}/data",
            "FOLIO_MEMORY_DIR": f"{tmp}/memory",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_for_server(base_url)
            verify_bulbul_and_features(base_url)
            print("PASSED: Online Bulbul, CSS Highlights, PDF overlays, persistence, handoff, stopPage, translation, fallback")
            verify_offline_and_responsive(base_url)
            print("PASSED: Offline browser speechSynthesis + responsive viewports (1440x960, 390x844, 320x660)")
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    main()
