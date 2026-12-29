"""Deterministic unit (Node VM) + Playwright browser E2E verification for Folio's adaptive planner."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PLANNER_JS = ROOT / "static" / "planner.js"


def _run_node_harness(test_body_js: str) -> dict:
    """Execute planner.js inside a clean Node VM browser-like sandbox with controllable clocks."""
    wrapper = textwrap.dedent(
        """
        const fs = require('fs');
        const vm = require('vm');
        const assert = require('assert');

        const code = fs.readFileSync(process.env.PLANNER_PATH, 'utf8');

        function makeEnv({ hour = 20 } = {}) {
          const storage = new Map();
          let monoMs = 100000;
          let baseDate = new Date(2026, 11, 29, hour, 15, 0, 0).getTime();
          const listeners = {};
          let microtasks = [];

          const sandbox = {
            console,
            Math,
            Number,
            String,
            Boolean,
            Array,
            Object,
            Set,
            Map,
            JSON,
            RegExp,
            Error,
            Promise,
            setTimeout,
            clearTimeout,
            queueMicrotask: (fn) => { microtasks.push(fn); },
            localStorage: {
              getItem: (k) => (storage.has(k) ? storage.get(k) : null),
              setItem: (k, v) => { storage.set(k, String(v)); },
              removeItem: (k) => { storage.delete(k); },
              clear: () => { storage.clear(); },
              dump: () => Object.fromEntries(storage.entries()),
            },
            performance: {
              now: () => monoMs,
            },
            Date: class extends Date {
              constructor(...args) {
                if (args.length === 0) super(baseDate);
                else super(...args);
              }
              static now() { return baseDate; }
            },
            document: {
              hidden: false,
              addEventListener: (ev, fn) => {
                (listeners[ev] = listeners[ev] || []).push(fn);
              },
            },
            dialog: { open: false },
            state: {
              reader: null,
              recapSpeaking: false,
              recapAudio: null,
              recording: false,
              rec: { max_minutes: 10 },
              lib: { books: [] },
            },
            toast: () => {},
            esc: (s) => String(s ?? ''),
            icon: () => '',
            cleanChapterTitle: (t) => t,
            $: () => null,
            api: async () => ({}),
            showDialog: () => {},
            openChapter: async () => {},
            goHome: () => {},
            render: () => {},
          };

          vm.createContext(sandbox);
          vm.runInContext(code, sandbox);

          return {
            sb: sandbox,
            storage,
            advanceSec(sec) {
              monoMs += sec * 1000;
              baseDate += sec * 1000;
            },
            setHour(h) {
              const d = new Date(baseDate);
              d.setHours(h, 15, 0, 0);
              baseDate = d.getTime();
            },
            flushMicrotasks() {
              while (microtasks.length) {
                const fn = microtasks.shift();
                fn();
              }
            },
            emit(ev) {
              for (const fn of (listeners[ev] || [])) fn();
            },
            words(n) {
              return [Array.from({ length: n }, (_, i) => 'word' + i).join(' ')];
            },
          };
        }
        """
    ) + "\n" + test_body_js

    env = dict(os.environ, PLANNER_PATH=str(PLANNER_JS))
    res = subprocess.run(
        ["node", "-e", wrapper],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    if res.returncode != 0:
        raise AssertionError(f"Node VM test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_cold_start_no_fabricated_personalization_and_privacy() -> None:
    out = _run_node_harness(
        """
        const env = makeEnv({ hour: 9 });
        const { sb, storage } = env;

        // Required exported globals check
        for (const fn of ['readingPace', 'suggestedMinutes', 'paceReason', 'startSitting', 'endSitting', 'interruptPace', 'measurePage', 'countPage']) {
          assert.strictEqual(typeof sb[fn], 'function', 'Missing global: ' + fn);
        }

        const csBook = { id: 'b_cs', title: 'Secret Systems Book', shelf: 'cs_ml', shelf_label: 'CS & ML' };
        const ficBook = { id: 'b_fic', title: 'Private Novel', shelf: 'fiction_narrative', shelf_label: 'Narrative' };
        const scanBook = { id: 'b_scan', title: 'Raw Scan', shelf: 'math_eng', needs_ocr: 1, ocr_done: 0 };

        // Zero history -> strict defaults, zero fabricated reasons across shelves or hours
        for (const h of [7, 14, 20, 23]) {
          env.setHour(h);
          for (const b of [csBook, ficBook, scanBook, null, undefined]) {
            assert.strictEqual(sb.readingPace(b), 220);
            assert.strictEqual(sb.suggestedMinutes(b), 10);
            assert.strictEqual(sb.paceReason(b), '');
          }
        }

        // Insufficient data (only 2 pages and 2 sittings) -> still defaults, no premature jump
        const r = { book: csBook, chapter: { id: 'c1', start_page: 1, end_page: 10 }, page: 1, clean: true };
        sb.startSitting(r, { minutes: 15, end_page: 4 });
        sb.measurePage(r, env.words(150));
        env.advanceSec(60); // 150 wpm
        sb.countPage(r);
        r.page = 2;
        sb.measurePage(r, env.words(160));
        env.advanceSec(60); // 160 wpm
        sb.endSitting(r, true); // sitting #1 (2 min)

        const r2 = { book: csBook, chapter: { id: 'c2', start_page: 1, end_page: 10 }, page: 1, clean: true };
        sb.startSitting(r2, { minutes: 25, end_page: 8 });
        env.advanceSec(24 * 60); // wait: single segment > 600s is idle! Do 4 clean 6-min page steps:
        r2._pace = null;
        sb.startSitting(r2, { minutes: 25, end_page: 8 });
        for (let p = 1; p <= 4; p++) {
          r2.page = p;
          if (p > 1) env.flushMicrotasks();
          env.advanceSec(360); // 6 min per page without word sample so pages stay at 2
          if (p < 4) sb.countPage(r2);
        }
        sb.endSitting(r2, true); // sitting #2 (24 min)

        assert.strictEqual(sb.readingPace(csBook), 220);
        assert.strictEqual(sb.suggestedMinutes(csBook), 10);
        assert.strictEqual(sb.paceReason(csBook), '');

        // Privacy audit: no titles, IDs, chapter IDs, or words stored in localStorage
        const rawDump = JSON.stringify(sb.localStorage.dump());
        for (const forbidden of ['Secret Systems Book', 'Private Novel', 'b_cs', 'b_fic', 'c1', 'c2', 'word0']) {
          assert(!rawDump.includes(forbidden), 'Leaked identifier into localStorage: ' + forbidden);
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert out["ok"] is True


def test_per_shelf_robust_median_and_outlier_bounds() -> None:
    out = _run_node_harness(
        """
        const env = makeEnv({ hour: 19 });
        const { sb } = env;

        const csBook = { id: 'b1', shelf: 'cs_ml', shelf_label: 'CS & ML' };
        const ficBook = { id: 'b2', shelf: 'fiction_narrative', shelf_label: 'Narrative' };
        const mindBook = { id: 'b3', shelf: 'philosophy_mind', shelf_label: 'Mind & Craft' };
        const scanBook = { id: 'b4', shelf: 'cs_ml', needs_ocr: 1, ocr_done: 0 };

        const r = { book: csBook, chapter: { id: 'c1', start_page: 1, end_page: 30 }, page: 1, clean: true };
        sb.startSitting(r);

        // 1. Out-of-bounds pages are ignored (<60 words, <15s, >600s, <80 wpm, >500 wpm)
        sb.measurePage(r, env.words(40)); // too few words
        env.advanceSec(30);
        sb.countPage(r);

        r.page = 2;
        sb.measurePage(r, env.words(150));
        env.advanceSec(8); // < 15s skim
        sb.countPage(r);

        r.page = 3;
        sb.measurePage(r, env.words(150));
        env.advanceSec(650); // > 600s walk-away
        sb.countPage(r);

        r.page = 4;
        sb.measurePage(r, env.words(100));
        env.advanceSec(100); // 60 wpm < 80 wpm
        sb.countPage(r);

        r.page = 5;
        sb.measurePage(r, env.words(300));
        env.advanceSec(20); // 900 wpm > 500 wpm
        sb.countPage(r);

        // Zero valid pages recorded so far
        assert.strictEqual(JSON.parse(sb.localStorage.getItem('folio.pace') || '{"pages":[]}').pages.length, 0);

        // 2. Three clean CS & ML pages around 160 wpm: 155, 160, 165
        for (const [pg, wpm] of [[6, 155], [7, 160], [8, 165]]) {
          r.page = pg;
          sb.measurePage(r, env.words(wpm)); // words == wpm read in 60s -> exact wpm
          env.advanceSec(60);
          sb.countPage(r);
        }

        assert.strictEqual(sb.readingPace(csBook), 160);
        assert(sb.paceReason(csBook).includes('160 wpm') && sb.paceReason(csBook).includes('CS & ML'));
        assert.strictEqual(sb.pacedMinutes(csBook, 16), Math.ceil(16 * 220 / 160));
        assert.strictEqual(sb.pacedMinutes(scanBook, 16), 16); // OCR scan keeps fixed time

        // Unread Narrative shelf is NOT fabricated from CS & ML pace
        assert.strictEqual(sb.readingPace(ficBook), 220);
        assert.strictEqual(sb.paceReason(ficBook), '');

        // 3. Extreme valid spike (490 wpm) does not skew robust median
        r.page = 9;
        sb.measurePage(r, env.words(490));
        env.advanceSec(60);
        sb.countPage(r);
        // [155, 160, 165, 490] -> median 162.5 -> rounded to 165 (vs mean 242.5)
        assert.strictEqual(sb.readingPace(csBook), 165);

        // 4. Narrative shelf adapts independently (~290 wpm)
        const rf = { book: ficBook, chapter: { id: 'f1', start_page: 1, end_page: 20 }, page: 1, clean: true };
        sb.startSitting(rf);
        for (const [pg, wpm] of [[1, 285], [2, 290], [3, 295]]) {
          rf.page = pg;
          sb.measurePage(rf, env.words(wpm));
          env.advanceSec(60);
          sb.countPage(rf);
        }
        assert.strictEqual(sb.readingPace(ficBook), 290);
        assert.strictEqual(sb.readingPace(csBook), 165);
        assert(sb.paceReason(ficBook).includes('290 wpm') && sb.paceReason(ficBook).includes('Narrative'));

        // Multi-shelf baseline (>=6 pages across >=2 shelves) gently informs unmeasured 3rd shelf
        const thirdPace = sb.readingPace(mindBook);
        assert(thirdPace >= 165 && thirdPace <= 290);

        // 5. Ring buffer per shelf stays bounded (<= 12 per shelf)
        for (let p = 10; p < 30; p++) {
          r.page = p;
          sb.measurePage(r, env.words(170));
          env.advanceSec(60);
          sb.countPage(r);
        }
        const storedCs = JSON.parse(sb.localStorage.getItem('folio.pace')).pages.filter(x => x.s === 'cs_ml');
        assert(storedCs.length <= 12, 'Expected <=12 stored pages per shelf, got ' + storedCs.length);

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert out["ok"] is True


def test_distractions_unfold_audio_tabaway_rereads_and_jumps_ignored() -> None:
    out = _run_node_harness(
        """
        const env = makeEnv({ hour: 15 });
        const { sb } = env;
        const book = { id: 'b1', shelf: 'math_eng', shelf_label: 'Math & Eng' };

        // 1. Completed chapter reread, recall review, and bookmark source jump are ignored
        for (const extra of [
          { chapter: { id: 'c1', start_page: 1, end_page: 5, completed_at: '2026-12-01' } },
          { chapter: { id: 'c1', start_page: 1, end_page: 5 }, review: true },
          { chapter: { id: 'c1', start_page: 1, end_page: 5 }, source: { page: 2, block_idx: 0 } },
        ]) {
          const rr = { book, page: 1, clean: true, ...extra };
          sb.startSitting(rr);
          sb.measurePage(rr, env.words(180));
          env.advanceSec(60);
          sb.countPage(rr);
          env.advanceSec(120);
          sb.endSitting(rr, true);
        }
        let store = JSON.parse(sb.localStorage.getItem('folio.pace') || '{"pages":[],"sittings":[]}');
        assert.strictEqual(store.pages.length, 0);
        assert.strictEqual(store.sittings.length, 0);

        // 2. Pages strictly before chapter.last_read_page are ignored as rereads; resume page IS measured
        const rResume = {
          book,
          chapter: { id: 'c2', start_page: 1, end_page: 10, last_read_page: 4 },
          page: 2,
          clean: true,
        };
        sb.startSitting(rResume);
        sb.measurePage(rResume, env.words(180)); // page 2 < 4 -> reread!
        env.advanceSec(60);
        sb.countPage(rResume);
        assert.strictEqual(JSON.parse(sb.localStorage.getItem('folio.pace') || '{"pages":[]}').pages.length, 0);

        // 3. Unfold/audio/dialog interruptPace, tab-away visibilitychange, backward turn, and jump
        const r = { book, chapter: { id: 'c3', start_page: 1, end_page: 15 }, page: 1, clean: true };
        sb.state.reader = r;
        sb.startSitting(r, { minutes: 10, end_page: 6 });

        // Page 1: interrupted by unfold/audio/dialog -> ignored, next page clean!
        sb.measurePage(r, env.words(150));
        env.advanceSec(30);
        sb.interruptPace(r); // user unfolded or listened to Bulbul TTS
        env.advanceSec(45); // 45s spent in help/audio should NOT count toward page WPM or sitting duration
        sb.countPage(r);
        r.page = 2;
        env.flushMicrotasks();

        // Page 2: tab-away mid-page for 20 minutes -> ignored for both WPM and sitting length!
        sb.measurePage(r, env.words(150));
        env.advanceSec(20);
        sb.document.hidden = true;
        env.emit('visibilitychange');
        env.advanceSec(20 * 60); // 20 min away in another tab!
        sb.document.hidden = false;
        env.emit('visibilitychange');
        env.advanceSec(25);
        sb.countPage(r);
        r.page = 3;
        env.flushMicrotasks();

        // Page 3: clean read at 150 wpm -> recorded (#1)!
        sb.measurePage(r, env.words(150));
        env.advanceSec(60);
        sb.countPage(r);
        r.page = 4;
        env.flushMicrotasks();

        // Page 4: user reads 45s then clicks PREVIOUS back to page 3 -> rolled back!
        sb.measurePage(r, env.words(150));
        env.advanceSec(45);
        sb.countPage(r);
        r.page = 3; // went backward!
        env.flushMicrotasks();

        // Revisiting page 3 & page 4 -> ignored as rereads!
        sb.measurePage(r, env.words(150));
        env.advanceSec(60);
        sb.countPage(r);
        r.page = 4;
        env.flushMicrotasks();
        sb.measurePage(r, env.words(150));
        env.advanceSec(60);
        sb.countPage(r);

        // Page 5: clean read, then JUMPS straight to page 9 -> page 5 rolled back!
        r.page = 5;
        env.flushMicrotasks();
        sb.measurePage(r, env.words(150));
        env.advanceSec(60);
        sb.countPage(r);
        r.page = 9; // multi-page jump!
        env.flushMicrotasks();

        store = JSON.parse(sb.localStorage.getItem('folio.pace'));
        assert.strictEqual(store.pages.length, 1, 'Only page 3 should survive, got ' + JSON.stringify(store.pages));
        assert.strictEqual(store.pages[0].w, 150);

        // Sequential pages 10 and 11 (with finishReading setting completed_at right before endSitting)
        r.page = 10;
        // Start clean sitting for pages 10 -> 11
        sb.startSitting(r, { minutes: 10, end_page: 11 });
        sb.measurePage(r, env.words(145));
        env.advanceSec(60);
        sb.countPage(r);
        r.page = 11;
        env.flushMicrotasks();
        sb.measurePage(r, env.words(155));
        env.advanceSec(60);
        r.chapter.completed_at = true; //reading.js sets completed_at before endSitting
        sb.endSitting(r, true);
        sb.endSitting(r, false); // subsequent goHome() must be idempotent no-op!

        store = JSON.parse(sb.localStorage.getItem('folio.pace'));
        assert.strictEqual(store.pages.length, 3);
        assert.strictEqual(sb.readingPace(book), 150);
        assert.strictEqual(store.sittings.length, 1);
        assert.strictEqual(store.sittings[0].c, 1);
        assert(store.sittings[0].m >= 1.9 && store.sittings[0].m <= 2.1);

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert out["ok"] is True


def test_adaptive_durations_time_of_day_completed_length_and_regular_shelf() -> None:
    out = _run_node_harness(
        """
        const env = makeEnv({ hour: 8 });
        const { sb } = env;

        const csBook = { id: 'b1', shelf: 'cs_ml', shelf_label: 'CS & ML' };
        const ficBook = { id: 'b2', shelf: 'fiction_narrative', shelf_label: 'Narrative' };
        const philBook = { id: 'b3', shelf: 'philosophy_mind', shelf_label: 'Mind & Craft' };

        function runSitting(book, hour, totalMinutes, completed, plannedMinutes = 15) {
          env.setHour(hour);
          const steps = Math.max(2, Math.ceil(totalMinutes / 4));
          const secPerStep = (totalMinutes * 60) / steps;
          const r = {
            book,
            chapter: { id: 'ch_' + Math.random(), start_page: 1, end_page: 25 },
            page: 1,
            clean: true,
          };
          sb.startSitting(r, { minutes: plannedMinutes, end_page: 12 });
          for (let i = 1; i <= steps; i++) {
            r.page = i;
            if (i > 1) env.flushMicrotasks();
            sb.measurePage(r, env.words(Math.round(190 * secPerStep / 60)));
            env.advanceSec(secPerStep);
            if (i < steps) sb.countPage(r);
          }
          sb.endSitting(r, completed);
        }

        // 1. Accidental bounce (<90s unfinished) and 20-min idle walk-away are ignored
        const bounce = { book: csBook, chapter: { id: 'cb', start_page: 1, end_page: 10 }, page: 1, clean: true };
        sb.startSitting(bounce);
        env.advanceSec(35);
        sb.endSitting(bounce, false);

        const idle = { book: csBook, chapter: { id: 'ci', start_page: 1, end_page: 10 }, page: 1, clean: true };
        sb.startSitting(idle);
        env.advanceSec(25 * 60); // > 600s single-page idle discarded
        sb.endSitting(idle, true);
        assert.strictEqual(JSON.parse(sb.localStorage.getItem('folio.pace') || '{"sittings":[]}').sittings.length, 0);

        // 2. Reader plans 25 min in the morning across shelves, but actually stops after ~5.5 min
        runSitting(csBook, 8, 5.5, false, 25);
        runSitting(philBook, 9, 6.0, false, 25);
        runSitting(ficBook, 8, 5.0, true, 10);

        env.setHour(9); // morning
        assert.strictEqual(sb.suggestedMinutes(philBook), 5);
        assert(sb.paceReason(philBook).includes('5 min'));

        // 3. In the evening, the same reader completes ~23-minute sittings across shelves
        runSitting(philBook, 20, 23, true, 25);
        runSitting(ficBook, 21, 24, true, 25);
        runSitting(csBook, 19, 22, true, 25);

        env.setHour(9); // morning -> 5 min
        assert.strictEqual(sb.suggestedMinutes(philBook), 5);
        assert(sb.paceReason(philBook).toLowerCase().includes('morning'));

        env.setHour(20); // evening -> 25 min
        assert.strictEqual(sb.suggestedMinutes(philBook), 25);
        assert(sb.paceReason(philBook).toLowerCase().includes('evening'));

        // 4. Regular shelf adaptation when book is omitted (shelf & recommendations global defaults)
        sb.localStorage.clear();
        runSitting(philBook, 14, 15, true, 15);
        runSitting(philBook, 15, 16, true, 15);
        runSitting(philBook, 14, 14.5, true, 15);
        runSitting(csBook, 15, 6, true, 5); // 3 of 4 (75% >= 60%) on Mind & Craft

        env.setHour(14);
        assert.strictEqual(sb.readingPace(), 190);
        assert.strictEqual(sb.suggestedMinutes(), 15);
        assert(sb.paceReason().includes('Mind & Craft'));

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert out["ok"] is True


def _wait_for_server(url: str, timeout_s: float = 15.0) -> None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            if httpx.get(f"{url}/api/health", timeout=1.5).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Server did not start at {url}")


def test_browser_planner_adaptation_override_reset_and_mobile_layout() -> None:
    port = 8783
    url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(
            os.environ,
            FOLIO_PUBLIC_MODE="1",
            SARVAM_API_KEY="",
            FOLIO_DATA_DIR=str(Path(tmp) / "data"),
            FOLIO_MEMORY_DIR=str(Path(tmp) / "notes"),
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_for_server(url)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome")
                for width, height in [(1440, 960), (320, 660)]:
                    page = browser.new_page(viewport={"width": width, "height": height})
                    page.set_default_timeout(10000)
                    errors: list[str] = []
                    page.on("pageerror", lambda err, e=errors: e.append(str(err)))
                    page.on("console", lambda m, e=errors: e.append(m.text) if m.type == "error" else None)

                    page.goto(url)
                    page.wait_for_selector("#heroPlan", timeout=20000)

                    # 1. Cold start defaults & untouched savePlan does NOT lock in manual override
                    init_state = page.evaluate(
                        """() => {
                          const b = state.lib.books.find(x => x.id === getHeroPick().pick.book_id);
                          return {
                            pace: readingPace(b),
                            mins: suggestedMinutes(b),
                            reason: paceReason(b),
                          };
                        }"""
                    )
                    assert init_state == {"pace": 220, "mins": 10, "reason": ""}

                    page.click("#heroPlan")
                    page.wait_for_selector("#startPlan:enabled")
                    assert page.get_attribute('[data-minutes="10"]', "aria-pressed") == "true"
                    assert page.input_value("#pace") == "220"
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

                    # Save untouched pace plan -> should NOT lock in manual pace override
                    page.click("#savePlan")
                    page.wait_for_selector("#startSaved")

                    # 2. Simulate 3 organic pages (150 wpm) + 3 completed sittings (15 min) on hero book's shelf
                    adapted = page.evaluate(
                        """() => {
                          let fakeMono = 50000;
                          const origPerf = performance.now.bind(performance);
                          performance.now = () => fakeMono;
                          try {
                            const b = state.lib.books.find(x => x.id === getHeroPick().pick.book_id);
                            const words150 = [Array.from({ length: 150 }, (_, i) => 'w' + i).join(' ')];
                            for (let s = 0; s < 3; s++) {
                              const r = {
                                book: b,
                                chapter: { id: 'sim_' + s, start_page: 1, end_page: 20 },
                                page: 1,
                                clean: true,
                              };
                              startSitting(r, { minutes: 15, end_page: 6 });
                              for (let p = 1; p <= 3; p++) {
                                r.page = p;
                                measurePage(r, words150);
                                fakeMono += 60 * 1000; // 1 min/page -> 150 wpm
                                countPage(r);
                              }
                              for (let p = 4; p <= 6; p++) {
                                r.page = p;
                                measurePage(r, words150);
                                fakeMono += 240 * 1000; // 4 min/page -> total 15 min sitting
                                if (p < 6) countPage(r);
                              }
                              endSitting(r, true);
                            }
                            return {
                              pace: readingPace(b),
                              mins: suggestedMinutes(b),
                              reason: paceReason(b),
                            };
                          } finally {
                            performance.now = origPerf;
                          }
                        }"""
                    )
                    assert adapted["pace"] == 150
                    assert adapted["mins"] == 15
                    assert "150 wpm" in adapted["reason"] and "15 min" in adapted["reason"]

                    # Verify shelf_paces map (used by /api/recommend) preserves adapted shelf pace even with trailing scan books
                    shelf_paces = page.evaluate(
                        """() => {
                          const heroBook = state.lib.books.find(x => x.id === getHeroPick().pick.book_id);
                          const map = Object.fromEntries(state.lib.books.map(b => [b.shelf, readingPace(b)]));
                          return { shelf: heroBook.shelf, map };
                        }"""
                    )
                    assert shelf_paces["map"][shelf_paces["shelf"]] == 150

                    # Verify Unfinished Library dialog adapts duration and displays paceReason if present
                    if page.locator("#unfinished").count():
                        page.click("#unfinished")
                        page.wait_for_selector("#timeLibrary")
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        page.click("#dlgCloseBtn")

                    # 3. Open planner: automatically defaults to 15 min and 150 wpm with clear reason
                    page.click("#heroPlan")
                    page.wait_for_selector("#startPlan:enabled")
                    assert page.get_attribute('[data-minutes="15"]', "aria-pressed") == "true"
                    assert page.input_value("#pace") == "150"
                    assert "150 wpm" in page.inner_text("#paceReason")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    est_slow = page.inner_text("#estimate")

                    # 4. Manual override to 320 wpm -> persists, updates estimate & reason
                    page.evaluate(
                        """() => {
                          const s = document.querySelector('#pace');
                          s.value = '320';
                          s.dispatchEvent(new Event('input', { bubbles: true }));
                        }"""
                    )
                    page.wait_for_timeout(180)
                    page.wait_for_selector("#startPlan:enabled")
                    assert "Set manually · 320 wpm" in page.inner_text("#paceReason")
                    est_fast = page.inner_text("#estimate")
                    assert est_fast != est_slow or "Page" in est_fast
                    page.click("#savePlan")

                    manual_check = page.evaluate(
                        """() => {
                          const b = state.lib.books.find(x => x.id === getHeroPick().pick.book_id);
                          return { pace: readingPace(b), reason: paceReason(b) };
                        }"""
                    )
                    assert manual_check["pace"] == 320
                    assert "Set manually · 320 wpm" in manual_check["reason"]

                    # 5. Two-stage reset: first restores measured 150 wpm, second clears learned history to 220/10
                    page.click("#heroPlan")
                    page.wait_for_selector("#startPlan:enabled")
                    assert page.input_value("#pace") == "320"
                    assert "Use measured pace · 150 wpm" in page.inner_text("#resetPace")

                    page.click("#resetPace")
                    page.wait_for_selector("#startPlan:enabled")
                    assert page.input_value("#pace") == "150"
                    assert page.get_attribute('[data-minutes="15"]', "aria-pressed") == "true"
                    assert "Reset learned pace" in page.inner_text("#resetPace")

                    page.click("#resetPace")
                    page.wait_for_selector("#startPlan:enabled")
                    assert page.input_value("#pace") == "220"
                    assert page.get_attribute('[data-minutes="10"]', "aria-pressed") == "true"

                    reset_check = page.evaluate(
                        """() => {
                          const b = state.lib.books.find(x => x.id === getHeroPick().pick.book_id);
                          return { pace: readingPace(b), mins: suggestedMinutes(b), reason: paceReason(b) };
                        }"""
                    )
                    assert reset_check == {"pace": 220, "mins": 10, "reason": ""}
                    assert not errors, errors
                    page.close()
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    for fn in (
        test_cold_start_no_fabricated_personalization_and_privacy,
        test_per_shelf_robust_median_and_outlier_bounds,
        test_distractions_unfold_audio_tabaway_rereads_and_jumps_ignored,
        test_adaptive_durations_time_of_day_completed_length_and_regular_shelf,
        test_browser_planner_adaptation_override_reset_and_mobile_layout,
    ):
        fn()
        print("PASSED", fn.__name__)
