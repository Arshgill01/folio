// Sentence-synchronized Read Aloud for Folio — Bulbul TTS + offline speechSynthesis fallback.
(function () {
  'use strict';

  const MAX_SENTENCE_CHARS = 280;
  const MIN_MERGE_CHARS = 10;
  const CACHE_LIMIT = 24;
  const POS_STORAGE_KEY = 'listenPos';
  const RATE_STORAGE_KEY = 'listenRate';
  const POS_LIMIT = 120;
  const MAX_UNATTENDED_SENTENCES = 120;
  const RATES = [0.85, 1, 1.15, 1.3, 1.5];

  const ICONS = {
    speaker: '<path d="M11 5 6 9H2v6h4l5 4zM15.5 8.5a5 5 0 0 1 0 7M19 5a9.5 9.5 0 0 1 0 14"/>',
    play: '<path d="m7 4 13 8-13 8z" fill="currentColor" stroke="none"/>',
    pause: '<rect x="6" y="4" width="4" height="16" rx="1" fill="currentColor" stroke="none"/><rect x="14" y="4" width="4" height="16" rx="1" fill="currentColor" stroke="none"/>',
    prev: '<path d="m15 18-6-6 6-6M6 6v12"/>',
    next: '<path d="m9 18 6-6-6-6M18 6v12"/>',
    follow: '<circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="2.2" fill="currentColor" stroke="none"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
    close: '<path d="m6 6 12 12M6 18 18 6"/>',
  };

  const svgIcon = (name) =>
    `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[name] || ''}</svg>`;

  const hasCssHighlights = () =>
    typeof CSS !== 'undefined' && Boolean(CSS.highlights) && typeof Highlight !== 'undefined';

  const hasSpeechSynthesis = () =>
    typeof window !== 'undefined' &&
    'speechSynthesis' in window &&
    typeof window.SpeechSynthesisUtterance === 'function';

  const prefersReducedMotion = () =>
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function readPref(key, fallback) {
    if (typeof window.localValue === 'function') return window.localValue(key, fallback);
    try {
      const raw = localStorage.getItem('folio.' + key);
      return raw === null ? fallback : (JSON.parse(raw) ?? fallback);
    } catch (_) {
      return fallback;
    }
  }

  function writePref(key, val) {
    if (typeof window.keepLocal === 'function') return window.keepLocal(key, val);
    try {
      localStorage.setItem('folio.' + key, JSON.stringify(val));
      return true;
    } catch (_) {
      return false;
    }
  }

  function escHtml(s) {
    if (typeof window.esc === 'function') return window.esc(s);
    return String(s ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;');
  }

  function getReader(passed) {
    if (passed && passed.book && passed.chapter) return passed;
    return typeof state !== 'undefined' ? state.reader : null;
  }

  function getCurrentLang() {
    return (typeof state !== 'undefined' && state.readLang) || 'en-IN';
  }

  function getCurrentTheme() {
    const shell = document.querySelector('.shell');
    return shell?.dataset?.theme || readPref('theme', 'paper') || 'paper';
  }

  function isLiveApiConfigured() {
    return typeof state !== 'undefined' && Boolean(state.lib?.live_api_configured);
  }

  // LRU cache of synthesized audio Blobs keyed by `${lang}::${speakText}`
  const blobCache = new Map();
  // Active network fetches keyed by cacheKey -> { promise, controller, consumers }
  const inflightFetches = new Map();

  let activeAudio = null;
  let activeObjectUrl = '';
  let activeUtterance = null;
  let speechWatchdog = null;
  let restingTimer = null;
  let ignoreScrollUntil = 0;
  let bulbulBlockedSession = false;
  let bulbulCooldownUntil = 0;
  let fallbackToastShown = false;

  const initialRate = (() => {
    const saved = Number(readPref(RATE_STORAGE_KEY, 1));
    return RATES.includes(saved) ? saved : 1;
  })();

  const session = {
    active: false,
    playing: false,
    loadingAudio: false,
    usingOfflineVoice: false,
    seq: 0,
    bookId: '',
    chapterId: '',
    page: 0,
    lang: 'en-IN',
    rate: initialRate,
    follow: true,
    followDetached: false,
    sentences: [],
    idx: 0,
    activeSnippet: '',
    pageStatus: 'idle', // 'idle' | 'loading' | 'translating' | 'ready' | 'empty' | 'ocr_needed'
    statusNote: '',
    endedAtStopPage: false,
    autoAdvancingTo: null,
    steppingBackToPage: null,
    pendingStepBackToEnd: false,
    pendingLangRatio: null,
    needsSavedResolve: false,
    isCurrentlySpeaking: false,
    speechCharOffset: 0,
    unattendedCount: 0,
    restingMeta: null, // { bookId, chapterId, page, clean, idx, snippet }
  };

  /* ==================== POSITION PERSISTENCE ==================== */
  function posKey(bookId, chapterId, page) {
    return `${bookId}:${chapterId}:${page}`;
  }

  function normalizeSnippet(text) {
    return String(text || '').replace(/\s+/g, ' ').trim().slice(0, 64);
  }

  function getSavedPosition(bookId, chapterId, page) {
    if (!bookId || !chapterId || !page) return null;
    const map = readPref(POS_STORAGE_KEY, {});
    if (!map || typeof map !== 'object') return null;
    const entry = map[posKey(bookId, chapterId, page)];
    if (!entry || typeof entry.idx !== 'number' || entry.idx < 0) return null;
    return entry;
  }

  function saveSentencePosition(bookId, chapterId, page, idx, text) {
    if (!bookId || !chapterId || !page || typeof idx !== 'number' || idx < 0) return;
    const raw = readPref(POS_STORAGE_KEY, {});
    const map = raw && typeof raw === 'object' ? { ...raw } : {};
    const key = posKey(bookId, chapterId, page);
    delete map[key];
    map[key] = {
      idx,
      snippet: normalizeSnippet(text),
      ts: Date.now(),
    };
    const keys = Object.keys(map);
    if (keys.length > POS_LIMIT) {
      keys
        .sort((a, b) => (map[a]?.ts || 0) - (map[b]?.ts || 0))
        .slice(0, keys.length - POS_LIMIT)
        .forEach((k) => delete map[k]);
    }
    writePref(POS_STORAGE_KEY, map);
  }

  function matchSentenceBySnippet(sentences, fallbackIdx, snippet) {
    if (!sentences.length) return 0;
    const clamped = Math.max(0, Math.min(sentences.length - 1, fallbackIdx || 0));
    const cleanSnip = normalizeSnippet(snippet);
    if (!cleanSnip) return clamped;
    const probe = cleanSnip.slice(0, 32).toLowerCase();
    if (normalizeSnippet(sentences[clamped]?.text).toLowerCase().startsWith(probe)) {
      return clamped;
    }
    const exactIdx = sentences.findIndex((s) =>
      normalizeSnippet(s.text).toLowerCase().startsWith(probe)
    );
    if (exactIdx >= 0) return exactIdx;
    if (probe.length >= 14) {
      const sub = probe.slice(0, 18);
      const fuzzyIdx = sentences.findIndex((s) =>
        normalizeSnippet(s.text).toLowerCase().includes(sub)
      );
      if (fuzzyIdx >= 0) return fuzzyIdx;
    }
    return clamped;
  }

  function resolveInitialSentenceIndex(r, sentences) {
    if (!sentences.length) return 0;
    if (r.selectedBlockIdx !== null && r.selectedBlockIdx !== undefined) {
      const blkHit = sentences.findIndex((s) => s.blockIdx === r.selectedBlockIdx);
      if (blkHit >= 0) return blkHit;
    }
    const saved = getSavedPosition(r.book.id, r.chapter.id, r.page);
    if (!saved) return 0;
    return matchSentenceBySnippet(sentences, saved.idx, saved.snippet);
  }

  /* ==================== SENTENCE SEGMENTATION ==================== */
  const WORD_CHAR_RE = /[\p{L}\p{N}]/u;

  function makeSpeakText(raw) {
    const clean = String(raw || '').replace(/\s+/g, ' ').trim();
    if (!clean) return '';
    if (clean.length >= 3) return clean;
    if (/^[IVXLCDM]+$/i.test(clean)) return 'Part ' + clean;
    if (/^\d+$/.test(clean)) return 'Section ' + clean;
    return clean + ' —';
  }

  function trimOffsets(fullText, start, end) {
    let s = start;
    let e = end;
    while (s < e && /\s/.test(fullText[s])) s++;
    while (e > s && /\s/.test(fullText[e - 1])) e--;
    return [s, e];
  }

  function splitLongSpan(fullText, start, end, maxLen) {
    const [s0, e0] = trimOffsets(fullText, start, end);
    if (e0 - s0 <= maxLen) return e0 > s0 ? [[s0, e0]] : [];

    const chunks = [];
    let cur = s0;
    while (cur < e0) {
      while (cur < e0 && /\s/.test(fullText[cur])) cur++;
      if (cur >= e0) break;
      if (e0 - cur <= maxLen) {
        const [ts, te] = trimOffsets(fullText, cur, e0);
        if (te > ts) chunks.push([ts, te]);
        break;
      }
      const windowSlice = fullText.slice(cur, cur + maxLen);
      let cutRel = -1;
      const minCut = Math.floor(maxLen * 0.38);

      // Prefer major clause boundaries (; : — –), then commas, then word spaces
      for (const pat of [/[;—–:]\s+/g, /,\s+/g, /\s+/g]) {
        let m;
        while ((m = pat.exec(windowSlice)) !== null) {
          const candidate = m.index + m[0].length;
          if (candidate >= minCut) cutRel = candidate;
        }
        if (cutRel >= minCut) break;
      }
      if (cutRel <= 0) cutRel = maxLen;
      const [ts, te] = trimOffsets(fullText, cur, cur + cutRel);
      if (te > ts) chunks.push([ts, te]);
      cur += cutRel;
    }
    return chunks;
  }

  function segmentTextWithOffsets(fullText, lang) {
    if (!fullText || !WORD_CHAR_RE.test(fullText)) return [];
    const rawSpans = [];

    if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
      let seg;
      try {
        seg = new Intl.Segmenter(lang || 'en', { granularity: 'sentence' });
      } catch (_) {
        seg = new Intl.Segmenter('en', { granularity: 'sentence' });
      }
      for (const part of seg.segment(fullText)) {
        const start = part.index;
        const end = part.index + part.segment.length;
        const [ts, te] = trimOffsets(fullText, start, end);
        if (te > ts && WORD_CHAR_RE.test(fullText.slice(ts, te))) {
          rawSpans.push([ts, te]);
        }
      }
    } else {
      const re = /[^.!?।॥\n]+(?:[.!?।॥]+['"”’)\]]*|\n+|$)/g;
      let m;
      while ((m = re.exec(fullText)) !== null) {
        const [ts, te] = trimOffsets(fullText, m.index, m.index + m[0].length);
        if (te > ts && WORD_CHAR_RE.test(fullText.slice(ts, te))) {
          rawSpans.push([ts, te]);
        }
      }
    }

    if (!rawSpans.length) {
      const [ts, te] = trimOffsets(fullText, 0, fullText.length);
      if (te > ts) rawSpans.push([ts, te]);
    }

    // Merge tiny fragments (e.g. "1." or "Fig. 2.") with neighbor in same block
    const merged = [];
    for (let i = 0; i < rawSpans.length; i++) {
      const [s, e] = rawSpans[i];
      const slice = fullText.slice(s, e);
      if (
        slice.length < MIN_MERGE_CHARS &&
        i + 1 < rawSpans.length &&
        rawSpans[i + 1][1] - s <= MAX_SENTENCE_CHARS
      ) {
        rawSpans[i + 1] = [s, rawSpans[i + 1][1]];
        continue;
      }
      if (
        slice.length < 4 &&
        merged.length > 0 &&
        e - merged[merged.length - 1][0] <= MAX_SENTENCE_CHARS
      ) {
        merged[merged.length - 1][1] = e;
        continue;
      }
      merged.push([s, e]);
    }

    // Enforce strict upper bound so /api/speak & Sarvam Bulbul never truncate
    const bounded = [];
    for (const [s, e] of merged) {
      for (const [bs, be] of splitLongSpan(fullText, s, e, MAX_SENTENCE_CHARS)) {
        const txt = fullText.slice(bs, be);
        if (WORD_CHAR_RE.test(txt)) bounded.push([bs, be]);
      }
    }

    return bounded.map(([charStart, charEnd]) => {
      const text = fullText.slice(charStart, charEnd).replace(/\s+/g, ' ').trim();
      return {
        charStart,
        charEnd,
        text,
        speakText: makeSpeakText(text),
      };
    });
  }

  function readElementFullText(el) {
    let out = '';
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      out += node.nodeValue || '';
    }
    return out;
  }

  function buildRangeForCharSpan(blockEl, charStart, charEnd) {
    if (!blockEl || !blockEl.isConnected) return null;
    const walker = document.createTreeWalker(blockEl, NodeFilter.SHOW_TEXT);
    let pos = 0;
    let startNode = null;
    let startOffset = 0;
    let endNode = null;
    let endOffset = 0;
    let lastTextNode = null;
    let node;

    while ((node = walker.nextNode())) {
      const len = (node.nodeValue || '').length;
      if (len > 0) lastTextNode = node;
      const nextPos = pos + len;
      if (!startNode && charStart <= nextPos) {
        startNode = node;
        startOffset = Math.max(0, Math.min(len, charStart - pos));
      }
      if (!endNode && charEnd <= nextPos) {
        endNode = node;
        endOffset = Math.max(0, Math.min(len, charEnd - pos));
        break;
      }
      pos = nextPos;
    }

    if (!startNode && lastTextNode) {
      startNode = lastTextNode;
      startOffset = 0;
    }
    if (!endNode && lastTextNode) {
      endNode = lastTextNode;
      endOffset = (lastTextNode.nodeValue || '').length;
    }
    if (!startNode || !endNode) return null;

    try {
      const range = document.createRange();
      range.setStart(startNode, startOffset);
      range.setEnd(endNode, endOffset);
      return range;
    } catch (_) {
      return null;
    }
  }

  function estimateBlockLines(block, totalChars) {
    const charsPerLine = Math.max(20, Math.round((block.w || 68) * 1.05));
    const byChars = Math.max(1, Math.round(Math.max(1, totalChars) / charsPerLine));
    const maxByHeight = Math.max(1, Math.round((block.h || 2) / 1.15));
    const minByHeight = Math.max(1, Math.floor((block.h || 2) / 3.4));
    return Math.max(minByHeight, Math.min(maxByHeight, byChars));
  }

  function computePdfSentenceBox(block, charStart, charEnd, totalChars, sentenceCountInBlock) {
    const bx = Number(block.x) || 0;
    const by = Number(block.y) || 0;
    const bw = Number(block.w) || 0;
    const bh = Number(block.h) || 0;
    const blockBox = { x: bx, y: by, w: bw, h: bh };
    if (sentenceCountInBlock <= 1 || totalChars <= 0 || bh <= 2.4) {
      return {
        x: Math.max(0, bx - 0.35),
        y: Math.max(0, by - 0.2),
        w: Math.min(100, bw + 0.7),
        h: Math.min(100, bh + 0.4),
        estLines: 1,
        blockBox,
      };
    }
    const estLines = estimateBlockLines(block, totalChars);
    const t0 = Math.max(0, Math.min(0.999, charStart / totalChars));
    const t1 = Math.max(t0 + 0.001, Math.min(1, charEnd / totalChars));
    const startLine = Math.floor(t0 * estLines);
    const endLine = Math.min(estLines - 1, Math.floor((t1 - 0.0005) * estLines));
    const lineH = bh / estLines;
    const bandY = by + startLine * lineH;
    const bandH = Math.max(lineH, (endLine - startLine + 1) * lineH);
    return {
      x: Math.max(0, bx - 0.35),
      y: Math.max(0, bandY - 0.16),
      w: Math.min(100, bw + 0.7),
      h: Math.min(100 - Math.max(0, bandY - 0.16), bandH + 0.32),
      estLines,
      blockBox,
    };
  }

  function extractPageSentences(r) {
    const lang = getCurrentLang();
    if (!r || !r.chapter) {
      return { status: 'empty', sentences: [], mode: 'clean', lang };
    }

    if (r.clean) {
      const isTranslated = lang !== 'en-IN';
      const tKey = `${r.chapter.id}:${r.page}:${lang}`;
      if (isTranslated && (r.translatingKey === tKey || !r.translations?.[tKey])) {
        if (!r.translatingKey && typeof window.fetchPageTranslation === 'function') {
          window.fetchPageTranslation(r.page, lang);
        }
        return { status: 'translating', sentences: [], mode: 'clean', lang };
      }

      const prose = document.querySelector('.shell .prose');
      const blockEls = prose
        ? Array.from(prose.querySelectorAll('.prose-heading, .prose-para, .prose-para-static'))
        : [];

      if (!blockEls.length) {
        const cleanPages = r.cleanPages || {};
        if (!(r.page in cleanPages)) {
          if (typeof window.fetchReflow === 'function') window.fetchReflow();
          return { status: 'loading', sentences: [], mode: 'clean', lang };
        }
        if (cleanPages[r.page] === null) {
          return { status: 'loading', sentences: [], mode: 'clean', lang };
        }
        const blkEntry = r.pageBlocks?.[r.page];
        if (!blkEntry && typeof window.fetchPageBlocks === 'function') {
          window.fetchPageBlocks(r.page);
          return { status: 'loading', sentences: [], mode: 'clean', lang };
        }
        return { status: 'empty', sentences: [], mode: 'clean', lang };
      }

      const sentences = [];
      blockEls.forEach((el, domIdx) => {
        const fullText = readElementFullText(el);
        const rawBlockIdx = el.dataset.cleanBidx;
        const blockIdx = rawBlockIdx !== undefined ? Number(rawBlockIdx) : -1 - domIdx;
        const segs = segmentTextWithOffsets(fullText, lang);
        for (const seg of segs) {
          sentences.push({
            idx: sentences.length,
            mode: 'clean',
            blockEl: el,
            blockIdx,
            charStart: seg.charStart,
            charEnd: seg.charEnd,
            text: seg.text,
            speakText: seg.speakText,
          });
        }
      });

      return {
        status: sentences.length ? 'ready' : 'empty',
        sentences,
        mode: 'clean',
        lang,
      };
    }

    // Original PDF mode
    const blkEntry = r.pageBlocks?.[r.page];
    if (!blkEntry) {
      if (typeof window.fetchPageBlocks === 'function') window.fetchPageBlocks(r.page);
      return { status: 'loading', sentences: [], mode: 'pdf', lang };
    }

    const blocks = blkEntry.blocks || [];
    if (blocks.length > 0) {
      const sentences = [];
      for (const blk of blocks) {
        const fullText = String(blk.text || '');
        const segs = segmentTextWithOffsets(fullText, 'en-IN');
        for (const seg of segs) {
          sentences.push({
            idx: sentences.length,
            mode: 'pdf',
            blockIdx: blk.idx,
            charStart: seg.charStart,
            charEnd: seg.charEnd,
            totalBlockChars: fullText.length,
            pdfBox: blk.ocr
              ? null
              : computePdfSentenceBox(blk, seg.charStart, seg.charEnd, fullText.length, segs.length),
            text: seg.text,
            speakText: seg.speakText,
          });
        }
      }
      return {
        status: sentences.length ? 'ready' : 'empty',
        sentences,
        mode: 'pdf',
        lang,
      };
    }

    if (blkEntry.needs_ocr && !r.book?.ocr_done) {
      return { status: 'ocr_needed', sentences: [], mode: 'pdf', lang };
    }

    // Rescued OCR or short heading-only PDF page fallback via cleanPages text
    const cleanPages = r.cleanPages || {};
    if (!(r.page in cleanPages)) {
      if (typeof window.fetchReflow === 'function') window.fetchReflow();
      return { status: 'loading', sentences: [], mode: 'pdf', lang };
    }
    if (cleanPages[r.page] === null) {
      return { status: 'loading', sentences: [], mode: 'pdf', lang };
    }
    const fallbackParas = cleanPages[r.page] || [];
    const sentences = [];
    fallbackParas.forEach((para, pIdx) => {
      const segs = segmentTextWithOffsets(para, 'en-IN');
      for (const seg of segs) {
        sentences.push({
          idx: sentences.length,
          mode: 'pdf',
          blockIdx: pIdx,
          charStart: seg.charStart,
          charEnd: seg.charEnd,
          totalBlockChars: para.length,
          pdfBox: null,
          text: seg.text,
          speakText: seg.speakText,
        });
      }
    });

    return {
      status: sentences.length ? 'ready' : 'empty',
      sentences,
      mode: 'pdf',
      lang,
    };
  }

  /* ==================== NON-DESTRUCTIVE HIGHLIGHTING & OVERLAYS ==================== */
  function syncThemeAttr() {
    document.documentElement.dataset.listenTheme = getCurrentTheme();
  }

  function clearAllHighlights(keepRestingTimer = false) {
    if (!keepRestingTimer && restingTimer) {
      clearTimeout(restingTimer);
      restingTimer = null;
      session.restingMeta = null;
    }
    if (hasCssHighlights()) {
      CSS.highlights.delete('folio-listen-current');
      if (!keepRestingTimer) CSS.highlights.delete('folio-listen-resting');
    }
    document.querySelectorAll('.listen-prose-overlay, .listen-pdf-layer').forEach((el) => el.remove());
  }

  function renderProseOverlay(range, kind) {
    document.querySelectorAll('.listen-prose-overlay').forEach((el) => el.remove());
    const prose = document.querySelector('.shell .prose');
    const host = prose?.parentElement;
    if (!prose || !host || !range) return;

    const rects = Array.from(range.getClientRects()).filter((rc) => rc.width > 0.5 && rc.height > 0.5);
    if (!rects.length) return;

    const hostRect = host.getBoundingClientRect();
    const proseRect = prose.getBoundingClientRect();
    const overlay = document.createElement('div');
    overlay.className = 'listen-prose-overlay';
    overlay.setAttribute('aria-hidden', 'true');

    // Left-margin brass reading guide bar aligned to active sentence lines
    const topPx = Math.min(...rects.map((rc) => rc.top)) - hostRect.top;
    const bottomPx = Math.max(...rects.map((rc) => rc.bottom)) - hostRect.top;
    const minLeftPx = Math.min(...rects.map((rc) => rc.left)) - hostRect.left;
    const pipLeft = Math.max(proseRect.left - hostRect.left + 6, minLeftPx - 12);

    const pip = document.createElement('i');
    pip.className = 'listen-prose-pip' + (kind === 'resting' ? ' is-resting' : '');
    pip.style.left = `${Math.round(pipLeft)}px`;
    pip.style.top = `${Math.round(topPx + 2)}px`;
    pip.style.height = `${Math.max(12, Math.round(bottomPx - topPx - 4))}px`;
    overlay.appendChild(pip);

    // Full line-box highlight rects ONLY as fallback if browser lacks CSS.highlights
    if (!hasCssHighlights()) {
      for (const rc of rects) {
        const box = document.createElement('i');
        box.className = 'listen-prose-rect' + (kind === 'resting' ? ' is-resting' : '');
        box.style.left = `${Math.round(rc.left - hostRect.left - 2)}px`;
        box.style.top = `${Math.round(rc.top - hostRect.top - 1)}px`;
        box.style.width = `${Math.round(rc.width + 4)}px`;
        box.style.height = `${Math.round(rc.height + 2)}px`;
        overlay.appendChild(box);
      }
    }

    host.appendChild(overlay);
  }

  function renderPdfOverlay(sent, kind) {
    document.querySelectorAll('.listen-pdf-layer').forEach((el) => el.remove());
    const pageEl = document.querySelector('.shell .page');
    if (!pageEl || !sent?.pdfBox) return;

    const layer = document.createElement('div');
    layer.className = 'listen-pdf-layer' + (kind === 'resting' ? ' is-resting' : '');
    layer.setAttribute('aria-hidden', 'true');

    const { x, y, w, h, blockBox } = sent.pdfBox;
    if (blockBox && (blockBox.h > h + 0.8)) {
      const blk = document.createElement('i');
      blk.className = 'listen-pdf-block';
      blk.style.left = `${blockBox.x}%`;
      blk.style.top = `${blockBox.y}%`;
      blk.style.width = `${blockBox.w}%`;
      blk.style.height = `${blockBox.h}%`;
      layer.appendChild(blk);
    }

    const band = document.createElement('i');
    band.className = 'listen-pdf-band';
    band.style.left = `${x}%`;
    band.style.top = `${y}%`;
    band.style.width = `${w}%`;
    band.style.height = `${h}%`;
    layer.appendChild(band);

    pageEl.appendChild(layer);
  }

  function applyHighlight(sent, kind = 'current') {
    syncThemeAttr();
    if (!sent) {
      clearAllHighlights(kind === 'resting');
      return;
    }

    if (kind === 'current' && restingTimer) {
      clearTimeout(restingTimer);
      restingTimer = null;
      session.restingMeta = null;
    }

    if (sent.mode === 'clean') {
      document.querySelectorAll('.listen-pdf-layer').forEach((el) => el.remove());
      const range = buildRangeForCharSpan(sent.blockEl, sent.charStart, sent.charEnd);
      if (!range) return;
      if (hasCssHighlights()) {
        CSS.highlights.delete('folio-listen-current');
        CSS.highlights.delete('folio-listen-resting');
        const hlName = kind === 'resting' ? 'folio-listen-resting' : 'folio-listen-current';
        const hl = new Highlight(range);
        hl.priority = 2;
        CSS.highlights.set(hlName, hl);
      }
      renderProseOverlay(range, kind);
    } else {
      if (hasCssHighlights()) {
        CSS.highlights.delete('folio-listen-current');
        CSS.highlights.delete('folio-listen-resting');
      }
      document.querySelectorAll('.listen-prose-overlay').forEach((el) => el.remove());
      renderPdfOverlay(sent, kind);
    }
  }

  function getActiveSentenceViewportRect(sent) {
    if (!sent) return null;
    if (sent.mode === 'clean') {
      const range = buildRangeForCharSpan(sent.blockEl, sent.charStart, sent.charEnd);
      if (!range) return sent.blockEl?.getBoundingClientRect() || null;
      const rect = range.getBoundingClientRect();
      if (rect && (rect.height > 0 || rect.width > 0)) return rect;
      return sent.blockEl?.getBoundingClientRect() || null;
    }
    const band = document.querySelector('.listen-pdf-band');
    if (band) return band.getBoundingClientRect();
    const pageEl = document.querySelector('.shell .page');
    return pageEl ? pageEl.getBoundingClientRect() : null;
  }

  function getReadingViewportBounds() {
    const header = document.querySelector('.shell .tool');
    const dock = document.getElementById('listenBar');
    const topSafe = (header ? header.getBoundingClientRect().bottom : 70) + 18;
    const bottomSafe = (dock ? dock.getBoundingClientRect().top : window.innerHeight - 16) - 18;
    return {
      topSafe,
      bottomSafe: Math.max(topSafe + 80, bottomSafe),
    };
  }

  function isSentenceInViewport(sent) {
    const rect = getActiveSentenceViewportRect(sent);
    if (!rect) return true;
    const { topSafe, bottomSafe } = getReadingViewportBounds();
    return rect.bottom > topSafe + 8 && rect.top < bottomSafe - 8;
  }

  function scheduleFollowScroll(sent, forceCenter = false) {
    if (!sent) return;
    ignoreScrollUntil = Date.now() + 750;
    requestAnimationFrame(() => {
      if (!session.active) return;
      if (session.sentences[session.idx] !== sent) return;
      if (!forceCenter && (!session.follow || session.followDetached)) return;
      scrollToSentence(sent, forceCenter);
    });
  }

  function scrollToSentence(sent, forceCenter = false) {
    const rect = getActiveSentenceViewportRect(sent);
    if (!rect) return;
    const { topSafe, bottomSafe } = getReadingViewportBounds();
    const comfortableHeight = Math.max(80, bottomSafe - topSafe);
    const outOfZone =
      rect.top < topSafe + 12 || rect.bottom > topSafe + comfortableHeight * 0.78;
    if (!forceCenter && !outOfZone) return;

    const targetTop = topSafe + Math.min(110, comfortableHeight * 0.24);
    const delta = rect.top - targetTop;
    if (Math.abs(delta) < 8) return;

    ignoreScrollUntil = Date.now() + 700;
    window.scrollBy({
      top: delta,
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
    });
  }

  /* ==================== BOUNDED TTS AUDIO ENGINE ==================== */
  function canUseBulbul() {
    if (!isLiveApiConfigured()) return false;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return false;
    if (bulbulBlockedSession) return false;
    if (Date.now() < bulbulCooldownUntil) return false;
    return true;
  }

  function rememberBlob(cacheKey, blob) {
    if (blobCache.has(cacheKey)) blobCache.delete(cacheKey);
    blobCache.set(cacheKey, blob);
    while (blobCache.size > CACHE_LIMIT) {
      const oldest = blobCache.keys().next().value;
      blobCache.delete(oldest);
    }
  }

  function abortUnusedPrefetches(keepCacheKey = null) {
    // Moving on to a sentence keeps the clips already loading after it.
    const keep = keepCacheKey ? session.sentences.slice(session.idx, session.idx + 3).map(n => `${session.lang}::${n.speakText}`) : [];
    for (const [key, entry] of inflightFetches.entries()) {
      if (key !== keepCacheKey && !keep.includes(key)) {
        entry.controller.abort();
        inflightFetches.delete(key);
      }
    }
  }

  function fetchBulbulBlob(speakText, langCode) {
    const cacheKey = `${langCode}::${speakText}`;
    if (blobCache.has(cacheKey)) {
      return Promise.resolve(blobCache.get(cacheKey));
    }
    if (inflightFetches.has(cacheKey)) {
      return inflightFetches.get(cacheKey).promise;
    }

    const controller = new AbortController();
    const promise = (async () => {
      try {
        const res = await fetch('/api/speak', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: speakText, language_code: langCode }),
          signal: controller.signal,
        });
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          const err = new Error(errData.detail || `Audio failed (${res.status})`);
          err.status = res.status;
          throw err;
        }
        const blob = await res.blob();
        if (!blob || blob.size === 0) {
          throw new Error('Empty audio response.');
        }
        rememberBlob(cacheKey, blob);
        return blob;
      } finally {
        inflightFetches.delete(cacheKey);
      }
    })();

    // Prevent unhandled rejection warning when a lookahead prefetch is aborted
    promise.catch(() => {});
    inflightFetches.set(cacheKey, { promise, controller });
    return promise;
  }

  function prefetchLookahead() {
    if (!session.active || !session.playing || !canUseBulbul()) return;
    // One sentence ahead, or two when the next is over before another clip could arrive.
    const next = session.sentences[session.idx + 1];
    if (!next || !next.speakText) return;
    const ready = fetchBulbulBlob(next.speakText, session.lang);
    const after = session.sentences[session.idx + 2];
    if (isShort(next) && after && after.speakText) fetchBulbulBlob(after.speakText, session.lang);
    return ready;
  }

  function isShort(sentence) {
    return sentence.speakText.length < 60;
  }

  function stopCurrentOutput() {
    if (speechWatchdog) {
      clearTimeout(speechWatchdog);
      speechWatchdog = null;
    }
    if (activeAudio) {
      const a = activeAudio;
      activeAudio = null;
      a.onended = null;
      a.onerror = null;
      a.onpause = null;
      try {
        a.pause();
        a.removeAttribute('src');
        a.load();
      } catch (_) {}
    }
    if (activeObjectUrl) {
      try {
        URL.revokeObjectURL(activeObjectUrl);
      } catch (_) {}
      activeObjectUrl = '';
    }
    if (activeUtterance) {
      activeUtterance.onend = null;
      activeUtterance.onerror = null;
      activeUtterance.onboundary = null;
      activeUtterance = null;
    }
    if (hasSpeechSynthesis()) {
      try {
        if (
          window.speechSynthesis.speaking ||
          window.speechSynthesis.pending ||
          window.speechSynthesis.paused
        ) {
          window.speechSynthesis.cancel();
        }
      } catch (_) {}
    }
    session.isCurrentlySpeaking = false;
    session.loadingAudio = false;
  }

  function cancelPlayback(abortAllFetches = false, keepKey = null) {
    session.seq += 1;
    stopCurrentOutput();
    if (abortAllFetches) abortUnusedPrefetches(keepKey);
  }

  function isPredominantlyAscii(txt) {
    let ascii = 0;
    let letters = 0;
    for (const ch of txt) {
      if (/\p{L}/u.test(ch)) {
        letters++;
        if ((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z')) ascii++;
      }
    }
    return letters > 0 && ascii / letters > 0.72;
  }

  function pickOfflineVoice(targetLang, speakText) {
    if (!hasSpeechSynthesis()) return { voice: null, lang: targetLang };
    const effectiveLang =
      targetLang !== 'en-IN' && isPredominantlyAscii(speakText) ? 'en-IN' : targetLang;
    let voices = [];
    try {
      voices = window.speechSynthesis.getVoices() || [];
    } catch (_) {
      voices = [];
    }
    if (!voices.length) return { voice: null, lang: effectiveLang };

    const norm = effectiveLang.toLowerCase();
    const base = norm.split('-')[0];
    const exact = voices.filter((v) => (v.lang || '').toLowerCase() === norm);
    const prefix = voices.filter((v) => (v.lang || '').toLowerCase().startsWith(base));
    const pool = exact.length ? exact : prefix;
    if (!pool.length) return { voice: null, lang: effectiveLang };

    const best =
      pool.find((v) => v.localService && /enhanced|premium|natural|siri/i.test(v.name)) ||
      pool.find((v) => v.localService) ||
      pool[0];
    return { voice: best, lang: best?.lang || effectiveLang };
  }

  function speakViaBrowser(sent, langCode, token, startOffset = 0) {
    if (token !== session.seq) return;
    if (!hasSpeechSynthesis()) {
      session.playing = false;
      session.isCurrentlySpeaking = false;
      session.statusNote = 'Voice playback is unavailable in this browser.';
      updateDockUI();
      return;
    }

    session.usingOfflineVoice = true;
    session.loadingAudio = false;
    session.isCurrentlySpeaking = true;
    session.statusNote = '';
    updateDockUI();

    const textToSpeak =
      startOffset > 0 && startOffset < sent.speakText.length - 2
        ? sent.speakText.slice(startOffset).trim()
        : sent.speakText;

    try {
      if (
        window.speechSynthesis.speaking ||
        window.speechSynthesis.pending ||
        window.speechSynthesis.paused
      ) {
        window.speechSynthesis.cancel();
      }
    } catch (_) {}

    const utterance = new window.SpeechSynthesisUtterance(textToSpeak || sent.speakText);
    activeUtterance = utterance;
    const { voice, lang } = pickOfflineVoice(langCode, textToSpeak || sent.speakText);
    if (voice) utterance.voice = voice;
    utterance.lang = lang;
    utterance.rate = session.rate;
    session.speechCharOffset = startOffset;

    const estMs = Math.max(12000, Math.ceil(((textToSpeak.length || 40) * 165) / session.rate));
    speechWatchdog = setTimeout(() => {
      if (token !== session.seq) return;
      stopCurrentOutput();
      onSentenceFinished(token);
    }, estMs);

    utterance.onboundary = (ev) => {
      if (token !== session.seq) return;
      if (typeof ev.charIndex === 'number') {
        session.speechCharOffset = startOffset + ev.charIndex;
      }
    };

    utterance.onend = () => {
      if (token !== session.seq) return;
      if (speechWatchdog) {
        clearTimeout(speechWatchdog);
        speechWatchdog = null;
      }
      activeUtterance = null;
      session.isCurrentlySpeaking = false;
      onSentenceFinished(token);
    };

    utterance.onerror = (ev) => {
      if (token !== session.seq) return;
      if (speechWatchdog) {
        clearTimeout(speechWatchdog);
        speechWatchdog = null;
      }
      const code = String(ev?.error || '');
      if (code === 'interrupted' || code === 'canceled') return;
      activeUtterance = null;
      session.playing = false;
      session.isCurrentlySpeaking = false;
      session.statusNote =
        code === 'not-allowed'
          ? 'Tap Play to start audio.'
          : 'Device speech unavailable for this sentence.';
      updateDockUI();
    };

    try {
      window.speechSynthesis.speak(utterance);
    } catch (_) {
      session.playing = false;
      session.isCurrentlySpeaking = false;
      session.statusNote = 'Device speech could not start.';
      updateDockUI();
    }
  }

  async function speakActiveSentence(startCharOffset = 0) {
    const r = getReader();
    if (!r || !session.active || !session.playing) return;
    if (typeof window.stopRecapAudio === 'function') window.stopRecapAudio();

    const sent = session.sentences[session.idx];
    if (!sent) return;

    const targetKey = `${session.lang}::${sent.speakText}`;
    cancelPlayback(true, targetKey);
    const token = session.seq;

    session.endedAtStopPage = false;
    session.statusNote = '';
    session.activeSnippet = normalizeSnippet(sent.text);
    saveSentencePosition(r.book.id, r.chapter.id, r.page, session.idx, sent.text);
    applyHighlight(sent, 'current');
    if (session.follow && !session.followDetached) {
      scheduleFollowScroll(sent, false);
    }
    syncMediaSession(r, sent);

    if (!canUseBulbul()) {
      speakViaBrowser(sent, session.lang, token, startCharOffset);
      return;
    }

    session.usingOfflineVoice = false;
    session.loadingAudio = !blobCache.has(targetKey);
    session.isCurrentlySpeaking = true;
    updateDockUI();

    let blob;
    try {
      const current = fetchBulbulBlob(sent.speakText, session.lang);
      // Hold a short line briefly, so it does not finish into silence.
      const next = isShort(sent) ? prefetchLookahead() : null;
      blob = await current;
      if (next) await Promise.race([next.catch(() => {}), new Promise(r => setTimeout(r, 1500))]);
    } catch (err) {
      if (token !== session.seq) return;
      if (err?.name === 'AbortError') return;

      if (err?.status === 400 || err?.status === 429) {
        bulbulBlockedSession = true;
      } else {
        bulbulCooldownUntil = Date.now() + 45000;
      }

      if (hasSpeechSynthesis()) {
        if (!fallbackToastShown && typeof window.toast === 'function') {
          fallbackToastShown = true;
          window.toast('Using device voice while Sarvam audio is unavailable.');
        }
        speakViaBrowser(sent, session.lang, token, 0);
        return;
      }

      session.loadingAudio = false;
      session.playing = false;
      session.isCurrentlySpeaking = false;
      session.statusNote = err?.message || 'Audio unavailable.';
      updateDockUI();
      return;
    }

    if (token !== session.seq || !session.active || !session.playing) return;

    session.loadingAudio = false;
    const audio = new Audio();
    const objUrl = URL.createObjectURL(blob);
    activeAudio = audio;
    activeObjectUrl = objUrl;
    audio.src = objUrl;
    audio.preload = 'auto';
    if ('preservesPitch' in audio) audio.preservesPitch = true;
    if ('webkitPreservesPitch' in audio) audio.webkitPreservesPitch = true;
    audio.playbackRate = session.rate;

    audio.onended = () => {
      if (token !== session.seq) return;
      stopCurrentOutput();
      onSentenceFinished(token);
    };

    audio.onerror = () => {
      if (token !== session.seq) return;
      stopCurrentOutput();
      if (hasSpeechSynthesis()) {
        speakViaBrowser(sent, session.lang, token, 0);
      } else {
        session.playing = false;
        session.statusNote = 'Could not play audio clip.';
        updateDockUI();
      }
    };

    audio.onpause = () => {
      // Sync UI if OS / headphones paused audio externally mid-clip
      if (token === session.seq && activeAudio === audio && !audio.ended && session.playing) {
        session.playing = false;
        session.isCurrentlySpeaking = false;
        updateDockUI();
      }
    };

    updateDockUI();

    try {
      await audio.play();
      if (token !== session.seq) {
        stopCurrentOutput();
        return;
      }
      audio.playbackRate = session.rate;
      prefetchLookahead();
    } catch (err) {
      if (token !== session.seq) return;
      stopCurrentOutput();
      if (err?.name === 'NotAllowedError') {
        session.playing = false;
        session.statusNote = 'Tap Play to start audio.';
        updateDockUI();
      } else if (hasSpeechSynthesis()) {
        speakViaBrowser(sent, session.lang, token, 0);
      } else {
        session.playing = false;
        session.statusNote = 'Tap Play to resume.';
        updateDockUI();
      }
    }
  }

  function onSentenceFinished(token) {
    if (token !== session.seq || !session.active || !session.playing) return;
    const r = getReader();
    if (!r) {
      stopListening();
      return;
    }

    session.unattendedCount += 1;
    if (session.unattendedCount >= MAX_UNATTENDED_SENTENCES) {
      session.playing = false;
      session.unattendedCount = 0;
      session.statusNote = 'Paused after extended listening — tap Play to continue.';
      updateDockUI();
      return;
    }

    // Advance to next sentence on current page
    if (session.idx + 1 < session.sentences.length) {
      session.idx += 1;
      speakActiveSentence();
      return;
    }

    // End of current page: auto-advance strictly up to r.stopPage
    const stopLimit = Math.min(
      r.chapter.end_page,
      typeof r.stopPage === 'number' ? r.stopPage : r.chapter.end_page
    );

    if (r.page < stopLimit && typeof window.changeReaderPage === 'function') {
      const nextPage = r.page + 1;
      session.autoAdvancingTo = nextPage;
      saveSentencePosition(r.book.id, r.chapter.id, nextPage, 0, '');
      window.changeReaderPage(nextPage);
      return;
    }

    // Reached r.stopPage (or chapter end) — pause gracefully without advancing further
    session.playing = false;
    session.isCurrentlySpeaking = false;
    session.endedAtStopPage = true;
    session.statusNote =
      stopLimit < r.chapter.end_page
        ? `Reached your pause point (p. ${stopLimit}).`
        : 'Reached the end of this chapter.';
    updateDockUI();
  }

  /* ==================== PLAYBACK CONTROLS ==================== */
  function pauseListening() {
    if (!session.active) return;
    session.playing = false;
    session.loadingAudio = false;
    abortUnusedPrefetches(null);

    if (activeAudio && !activeAudio.paused && !activeAudio.ended) {
      // Increment seq so onpause handler knows we initiated the pause, while keeping activeAudio resumable!
      session.seq += 1;
      try {
        activeAudio.pause();
      } catch (_) {}
      session.isCurrentlySpeaking = false;
    } else {
      cancelPlayback(true);
    }
    updateDockUI();
    updateToolbarButton();
  }

  function resumeListening() {
    const r = getReader();
    if (!r || !session.active) return;
    if (typeof window.stopRecapAudio === 'function') window.stopRecapAudio();
    session.unattendedCount = 0;
    session.statusNote = '';

    if (session.endedAtStopPage && session.sentences.length) {
      session.endedAtStopPage = false;
      session.idx = 0;
    }

    session.playing = true;
    updateToolbarButton();

    // If an HTMLAudioElement was paused mid-sentence on this exact sentence, resume seamlessly
    if (activeAudio && activeAudio.paused && !activeAudio.ended && activeAudio.currentTime > 0) {
      const token = ++session.seq;
      session.isCurrentlySpeaking = true;
      activeAudio.playbackRate = session.rate;
      activeAudio.onended = () => {
        if (token !== session.seq) return;
        stopCurrentOutput();
        onSentenceFinished(token);
      };
      activeAudio.onpause = () => {
        if (token === session.seq && activeAudio && !activeAudio.ended && session.playing) {
          session.playing = false;
          session.isCurrentlySpeaking = false;
          updateDockUI();
        }
      };
      updateDockUI();
      activeAudio
        .play()
        .then(() => {
          if (token === session.seq) prefetchLookahead();
        })
        .catch(() => {
          if (token === session.seq) speakActiveSentence();
        });
      return;
    }

    if (session.sentences.length) {
      speakActiveSentence();
    } else {
      updateDockUI();
    }
  }

  function togglePlayPause() {
    if (!session.active) {
      startListening();
      return;
    }
    if (session.playing) pauseListening();
    else resumeListening();
  }

  function jumpToSentence(newIdx, startPlaying = session.playing) {
    const r = getReader();
    if (!r || !session.sentences.length) return;
    const clamped = Math.max(0, Math.min(session.sentences.length - 1, newIdx));
    session.unattendedCount = 0;
    session.endedAtStopPage = false;
    session.statusNote = '';
    session.idx = clamped;
    const sent = session.sentences[clamped];
    session.activeSnippet = normalizeSnippet(sent?.text);
    saveSentencePosition(r.book.id, r.chapter.id, r.page, clamped, sent?.text || '');

    if (startPlaying) {
      session.playing = true;
      speakActiveSentence();
    } else {
      cancelPlayback(true);
      applyHighlight(sent, 'current');
      if (session.follow && !session.followDetached) {
        scheduleFollowScroll(sent, false);
      }
      updateDockUI();
    }
    updateToolbarButton();
  }

  function stepSentence(delta) {
    const r = getReader();
    if (!r || !session.active) return;
    session.unattendedCount = 0;

    if (!session.sentences.length) return;

    const target = session.idx + delta;
    if (target >= 0 && target < session.sentences.length) {
      jumpToSentence(target, session.playing);
      return;
    }

    if (delta < 0 && r.page > r.chapter.start_page && typeof window.changeReaderPage === 'function') {
      cancelPlayback(true);
      session.steppingBackToPage = r.page - 1;
      window.changeReaderPage(r.page - 1);
      return;
    }

    const stopLimit = Math.min(
      r.chapter.end_page,
      typeof r.stopPage === 'number' ? r.stopPage : r.chapter.end_page
    );
    if (delta > 0 && r.page < stopLimit && typeof window.changeReaderPage === 'function') {
      cancelPlayback(true);
      session.autoAdvancingTo = r.page + 1;
      saveSentencePosition(r.book.id, r.chapter.id, r.page + 1, 0, '');
      window.changeReaderPage(r.page + 1);
    }
  }

  function cyclePace() {
    session.unattendedCount = 0;
    const curIdx = RATES.indexOf(session.rate);
    const nextRate = RATES[(curIdx + 1) % RATES.length];
    session.rate = nextRate;
    writePref(RATE_STORAGE_KEY, nextRate);

    if (activeAudio) {
      activeAudio.playbackRate = nextRate;
      updateDockUI();
      return;
    }

    if (session.active && session.playing && session.usingOfflineVoice && session.sentences[session.idx]) {
      // Restart offline utterance from last word boundary at the new rate
      const resumeOffset = session.speechCharOffset || 0;
      speakActiveSentence(resumeOffset);
      return;
    }

    updateDockUI();
  }

  function handleFollowButton() {
    const sent = session.sentences[session.idx];
    if (session.follow && session.followDetached) {
      session.followDetached = false;
      if (sent) scrollToSentence(sent, true);
      updateDockUI();
      return;
    }
    session.follow = !session.follow;
    session.followDetached = false;
    if (session.follow && sent) {
      scrollToSentence(sent, true);
    }
    updateDockUI();
  }

  function startListening(explicitSentenceIdx = null) {
    const r = getReader();
    if (!r) return;
    if (!canUseBulbul() && !hasSpeechSynthesis()) {
      if (typeof window.toast === 'function') {
        window.toast('Read aloud requires Sarvam Bulbul or browser speech synthesis.');
      }
      return;
    }
    if (typeof window.stopRecapAudio === 'function') window.stopRecapAudio();

    if (restingTimer) {
      clearTimeout(restingTimer);
      restingTimer = null;
      session.restingMeta = null;
    }

    session.active = true;
    session.playing = true;
    session.bookId = r.book.id;
    session.chapterId = r.chapter.id;
    session.page = r.page;
    session.lang = getCurrentLang();
    session.followDetached = false;
    session.endedAtStopPage = false;
    session.statusNote = '';
    session.unattendedCount = 0;

    const extracted = extractPageSentences(r);
    session.pageStatus = extracted.status;
    session.sentences = extracted.sentences;

    document.querySelector('.shell')?.classList.add('is-listening');
    mountOrUpdateDock(r);
    updateToolbarButton();

    if (extracted.status === 'ready' && extracted.sentences.length) {
      session.needsSavedResolve = false;
      session.idx =
        typeof explicitSentenceIdx === 'number'
          ? Math.max(0, Math.min(extracted.sentences.length - 1, explicitSentenceIdx))
          : resolveInitialSentenceIndex(r, extracted.sentences);
      speakActiveSentence();
    } else {
      session.needsSavedResolve = explicitSentenceIdx === null;
      session.idx = typeof explicitSentenceIdx === 'number' ? explicitSentenceIdx : 0;
      if (extracted.status === 'empty' || extracted.status === 'ocr_needed') {
        session.playing = false;
      }
      updateDockUI();
    }
  }

  function stopListening(opts = {}) {
    const handoff = Boolean(opts && opts.handoff);
    const r = getReader();
    const wasActive = session.active;
    const currentSent =
      wasActive && session.sentences.length ? session.sentences[session.idx] : null;

    if (wasActive && r && currentSent && session.bookId === r.book?.id && session.chapterId === r.chapter?.id && session.page === r.page) {
      saveSentencePosition(r.book.id, r.chapter.id, r.page, session.idx, currentSent.text);
    }

    cancelPlayback(true);
    clearMediaSession();

    session.active = false;
    session.playing = false;
    session.loadingAudio = false;
    session.isCurrentlySpeaking = false;
    session.endedAtStopPage = false;
    session.autoAdvancingTo = null;
    session.steppingBackToPage = null;
    session.pendingStepBackToEnd = false;
    session.pendingLangRatio = null;
    session.needsSavedResolve = false;
    session.statusNote = '';
    session.sentences = [];

    document.getElementById('listenBar')?.remove();
    document.querySelector('.shell')?.classList.remove('is-listening');

    if (handoff && wasActive && r && currentSent) {
      if (!isSentenceInViewport(currentSent)) {
        scrollToSentence(currentSent, true);
      }
      applyHighlight(currentSent, 'resting');
      session.restingMeta = {
        bookId: r.book.id,
        chapterId: r.chapter.id,
        page: r.page,
        clean: Boolean(r.clean),
        idx: currentSent.idx,
        snippet: normalizeSnippet(currentSent.text),
      };
      if (restingTimer) clearTimeout(restingTimer);
      restingTimer = setTimeout(() => {
        restingTimer = null;
        session.restingMeta = null;
        clearAllHighlights(false);
      }, 3600);
    } else {
      clearAllHighlights(false);
    }

    updateToolbarButton();
  }

  /* ==================== MEDIA SESSION ==================== */
  function syncMediaSession(r, sent) {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator) || !r) return;
    try {
      if (typeof MediaMetadata !== 'undefined') {
        const chTitle =
          typeof window.cleanChapterTitle === 'function'
            ? window.cleanChapterTitle(r.chapter.title)
            : r.chapter.title;
        navigator.mediaSession.metadata = new MediaMetadata({
          title: `${chTitle} · p. ${r.page}`,
          artist: r.book.author || 'Folio',
          album: r.book.title || '',
        });
      }
      navigator.mediaSession.setActionHandler('play', () => resumeListening());
      navigator.mediaSession.setActionHandler('pause', () => pauseListening());
      navigator.mediaSession.setActionHandler('previoustrack', () => stepSentence(-1));
      navigator.mediaSession.setActionHandler('nexttrack', () => stepSentence(1));
      navigator.mediaSession.setActionHandler('stop', () => stopListening({ handoff: true }));
    } catch (_) {}
  }

  function clearMediaSession() {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    try {
      ['play', 'pause', 'previoustrack', 'nexttrack', 'stop'].forEach((act) => {
        navigator.mediaSession.setActionHandler(act, null);
      });
    } catch (_) {}
  }

  /* ==================== DOCK & TOOLBAR UI ==================== */
  function formatRate(rate) {
    return (Number.isInteger(rate) ? String(rate) : String(rate).replace(/0+$/, '')) + '×';
  }

  function getLangNativeLabel(code) {
    if (typeof state !== 'undefined' && Array.isArray(state.languages)) {
      const hit = state.languages.find((l) => l.code === code);
      if (hit) return hit.native || hit.name;
    }
    return code;
  }

  function updateToolbarButton() {
    const btn = document.getElementById('listenBook');
    if (!btn) return;
    if (!btn.getAttribute('type')) btn.setAttribute('type', 'button');

    if (!btn.innerHTML.trim()) {
      btn.innerHTML = `${svgIcon('speaker')}<span>Listen</span>`;
    }

    const r = getReader();
    const saved = r ? getSavedPosition(r.book?.id, r.chapter?.id, r.page) : null;
    const hasSaved = Boolean(saved && saved.idx > 0);

    btn.setAttribute('aria-pressed', String(session.active));
    btn.classList.toggle('speak-active', session.active);
    btn.classList.toggle('has-saved-pos', !session.active && hasSaved);
    btn.setAttribute(
      'aria-label',
      session.active
        ? 'Stop listening and return to reading'
        : hasSaved
          ? `Resume listening on page ${r.page}`
          : 'Listen to this page'
    );
    btn.title = btn.getAttribute('aria-label');
  }

  function mountOrUpdateDock(r) {
    const shell = document.querySelector('.shell');
    if (!shell || !session.active) return;

    let dock = document.getElementById('listenBar');
    if (!dock || !shell.contains(dock)) {
      dock?.remove();
      dock = document.createElement('section');
      dock.id = 'listenBar';
      dock.className = 'listen-dock';
      dock.setAttribute('role', 'region');
      dock.setAttribute('aria-label', 'Read aloud controls');
      dock.innerHTML = `
        <div class="listen-progress" aria-hidden="true"><i id="listenProgFill"></i></div>
        <div class="listen-inner">
          <div class="listen-caption">
            <span class="listen-meta" id="listenMeta"></span>
            <button type="button" class="listen-excerpt" id="listenExcerpt" title="Scroll to current sentence"></button>
          </div>
          <div class="listen-controls">
            <div class="listen-transport">
              <button type="button" class="listen-btn" id="listenPrev" aria-label="Previous sentence" title="Previous sentence ([)">${svgIcon('prev')}</button>
              <button type="button" class="listen-play" id="listenToggle" aria-label="Pause"></button>
              <button type="button" class="listen-btn" id="listenNext" aria-label="Next sentence" title="Next sentence (])">${svgIcon('next')}</button>
            </div>
            <div class="listen-tools">
              <button type="button" class="listen-btn listen-pill" id="listenPace" aria-label="Playback pace"></button>
              <button type="button" class="listen-btn listen-pill listen-follow" id="listenFollow" aria-label="Follow current sentence"></button>
              <button type="button" class="listen-btn listen-close" id="listenClose" aria-label="Return to reading" title="Return to reading">${svgIcon('close')}<span class="listen-btn-lbl">Stop</span></button>
            </div>
          </div>
          <span class="listen-sr" role="status" aria-live="polite" aria-atomic="true" id="listenLive"></span>
        </div>
      `;
      shell.appendChild(dock);

      dock.querySelector('#listenPrev').addEventListener('click', () => stepSentence(-1));
      dock.querySelector('#listenToggle').addEventListener('click', togglePlayPause);
      dock.querySelector('#listenNext').addEventListener('click', () => stepSentence(1));
      dock.querySelector('#listenPace').addEventListener('click', cyclePace);
      dock.querySelector('#listenFollow').addEventListener('click', handleFollowButton);
      dock.querySelector('#listenClose').addEventListener('click', () => stopListening({ handoff: true }));
      dock.querySelector('#listenExcerpt').addEventListener('click', () => {
        const sent = session.sentences[session.idx];
        if (sent) {
          session.followDetached = false;
          scrollToSentence(sent, true);
          updateDockUI();
        }
      });
    }

    updateDockUI(r);
  }

  function updateDockUI(passedR) {
    const dock = document.getElementById('listenBar');
    if (!dock || !session.active) return;
    const r = getReader(passedR);

    const total = session.sentences.length;
    const cur = total ? Math.min(total, session.idx + 1) : 0;
    const pct = total ? Math.round((cur / total) * 100) : 0;

    const progFill = dock.querySelector('#listenProgFill');
    if (progFill) progFill.style.width = `${pct}%`;

    const voiceTag = session.usingOfflineVoice || !canUseBulbul() ? 'Device voice' : '';
    const metaEl = dock.querySelector('#listenMeta');
    const excerptEl = dock.querySelector('#listenExcerpt');
    const liveEl = dock.querySelector('#listenLive');

    let metaTxt = [total ? `${cur} / ${total}` : '', voiceTag].filter(Boolean).join(' · ');
    let excerptTxt = '';
    let liveAnnouncement = '';

    if (session.pageStatus === 'translating') {
      metaTxt = 'Translating';
      excerptTxt = `Translating page ${r?.page || ''} into ${getLangNativeLabel(session.lang)}…`;
      liveAnnouncement = excerptTxt;
    } else if (session.pageStatus === 'loading') {
      metaTxt = 'Loading';
      excerptTxt = `Preparing page ${r?.page || ''}…`;
    } else if (session.pageStatus === 'ocr_needed') {
      metaTxt = `Page ${r?.page || ''}`;
      excerptTxt = 'Scanned page — identify via Document AI to listen.';
      liveAnnouncement = excerptTxt;
    } else if (session.pageStatus === 'empty' || !total) {
      metaTxt = `Page ${r?.page || ''}`;
      excerptTxt = 'No readable text on this page.';
      liveAnnouncement = excerptTxt;
    } else {
      const sent = session.sentences[session.idx];
      if (session.loadingAudio) metaTxt = `${cur} / ${total} · Loading`;
      excerptTxt = session.statusNote || (sent ? `“${sent.text}”` : '');
      if (session.statusNote) liveAnnouncement = session.statusNote;
    }

    if (metaEl) metaEl.textContent = metaTxt;
    if (excerptEl) excerptEl.textContent = excerptTxt;
    if (liveEl && liveEl.textContent !== liveAnnouncement) {
      liveEl.textContent = liveAnnouncement;
    }

    const toggleBtn = dock.querySelector('#listenToggle');
    if (toggleBtn) {
      const showPause = session.playing;
      const lbl = session.loadingAudio ? 'Loading' : showPause ? 'Pause' : session.endedAtStopPage ? 'Replay' : 'Play';
      toggleBtn.innerHTML = `${svgIcon(showPause ? 'pause' : 'play')}<span class="listen-play-lbl">${escHtml(lbl)}</span>`;
      toggleBtn.setAttribute('aria-label', showPause ? 'Pause read aloud' : 'Play read aloud');
      toggleBtn.title = showPause ? 'Pause (Space)' : 'Play (Space)';
      toggleBtn.classList.toggle('is-busy', session.loadingAudio);
      toggleBtn.disabled =
        session.pageStatus === 'loading' ||
        session.pageStatus === 'translating' ||
        session.pageStatus === 'empty' ||
        session.pageStatus === 'ocr_needed';
    }

    const prevBtn = dock.querySelector('#listenPrev');
    const nextBtn = dock.querySelector('#listenNext');
    if (prevBtn && r) {
      prevBtn.disabled = !total || (session.idx <= 0 && r.page <= r.chapter.start_page);
    }
    if (nextBtn && r) {
      const stopLimit = Math.min(
        r.chapter.end_page,
        typeof r.stopPage === 'number' ? r.stopPage : r.chapter.end_page
      );
      nextBtn.disabled = !total || (session.idx >= total - 1 && r.page >= stopLimit);
    }

    const paceBtn = dock.querySelector('#listenPace');
    if (paceBtn) {
      const rateStr = formatRate(session.rate);
      paceBtn.textContent = rateStr;
      paceBtn.setAttribute('aria-label', `Playback pace ${rateStr}`);
      paceBtn.title = `Change playback pace (${rateStr})`;
    }

    const followBtn = dock.querySelector('#listenFollow');
    if (followBtn) {
      const detached = session.follow && session.followDetached;
      followBtn.setAttribute('aria-pressed', String(session.follow && !detached));
      followBtn.classList.toggle('is-detached', detached);
      const lbl = detached ? 'Locate' : 'Follow';
      followBtn.innerHTML = `${svgIcon('follow')}<span class="listen-btn-lbl">${lbl}</span>`;
      followBtn.setAttribute(
        'aria-label',
        detached ? 'Jump back to current spoken sentence' : 'Follow current sentence'
      );
      followBtn.title = followBtn.getAttribute('aria-label');
    }
  }

  /* ==================== CLICK-TO-START-HERE HIT TESTING ==================== */
  function hasActiveTextSelection() {
    const sel = typeof window.getSelection === 'function' ? window.getSelection() : null;
    return Boolean(sel && !sel.isCollapsed && sel.toString().trim().length > 0);
  }

  function resolveProseSentenceAtPoint(clientX, clientY, targetEl, sentences) {
    if (!sentences.length) return -1;
    const clickedBlock = targetEl?.closest?.('.prose-heading, .prose-para, .prose-para-static');
    const candidates = clickedBlock
      ? sentences.filter((s) => s.blockEl === clickedBlock)
      : sentences;
    if (!candidates.length) return -1;

    // 1. Exact character hit via caretRangeFromPoint / caretPositionFromPoint
    let caretNode = null;
    let caretOffset = 0;
    if (typeof document.caretRangeFromPoint === 'function') {
      const cr = document.caretRangeFromPoint(clientX, clientY);
      if (cr) {
        caretNode = cr.startContainer;
        caretOffset = cr.startOffset;
      }
    } else if (typeof document.caretPositionFromPoint === 'function') {
      const cp = document.caretPositionFromPoint(clientX, clientY);
      if (cp) {
        caretNode = cp.offsetNode;
        caretOffset = cp.offset;
      }
    }

    if (caretNode && caretNode.nodeType === Node.TEXT_NODE) {
      const hostBlock =
        clickedBlock && clickedBlock.contains(caretNode)
          ? clickedBlock
          : sentences.find((s) => s.blockEl?.contains(caretNode))?.blockEl;
      if (hostBlock) {
        const walker = document.createTreeWalker(hostBlock, NodeFilter.SHOW_TEXT);
        let charPos = 0;
        let n;
        let found = false;
        while ((n = walker.nextNode())) {
          if (n === caretNode) {
            charPos += caretOffset;
            found = true;
            break;
          }
          charPos += (n.nodeValue || '').length;
        }
        if (found) {
          const blockSents = sentences.filter((s) => s.blockEl === hostBlock);
          const direct = blockSents.find((s) => charPos >= s.charStart && charPos <= s.charEnd);
          if (direct) return direct.idx;
          let best = blockSents[0];
          let bestDist = Infinity;
          for (const s of blockSents) {
            const d = charPos < s.charStart ? s.charStart - charPos : charPos - s.charEnd;
            if (d < bestDist) {
              bestDist = d;
              best = s;
            }
          }
          if (best) return best.idx;
        }
      }
    }

    // 2. Geometric fallback against live Range client rects
    let nearestIdx = candidates[0].idx;
    let nearestDist = Infinity;
    for (const s of candidates) {
      const range = buildRangeForCharSpan(s.blockEl, s.charStart, s.charEnd);
      if (!range) continue;
      for (const rc of range.getClientRects()) {
        const dx = clientX < rc.left ? rc.left - clientX : clientX > rc.right ? clientX - rc.right : 0;
        const dy = clientY < rc.top ? rc.top - clientY : clientY > rc.bottom ? clientY - rc.bottom : 0;
        if (dx === 0 && dy === 0) return s.idx;
        const dist = dx * dx + dy * dy;
        if (dist < nearestDist) {
          nearestDist = dist;
          nearestIdx = s.idx;
        }
      }
    }
    return nearestIdx;
  }

  function resolvePdfSentenceAtPoint(pageEl, clientX, clientY, targetEl, sentences) {
    if (!sentences.length || !pageEl) return -1;
    const rect = pageEl.getBoundingClientRect();
    if (!rect.width || !rect.height) return -1;
    const xPct = ((clientX - rect.left) / rect.width) * 100;
    const yPct = ((clientY - rect.top) / rect.height) * 100;

    const hitBtn = targetEl?.closest?.('.para-hit');
    let blockSents = [];
    if (hitBtn && hitBtn.dataset.blockIdx !== undefined) {
      const bIdx = Number(hitBtn.dataset.blockIdx);
      blockSents = sentences.filter((s) => s.blockIdx === bIdx);
    }

    if (!blockSents.length) {
      // Find block containing click or nearest vertically
      let bestBlockIdx = null;
      let bestDist = Infinity;
      for (const s of sentences) {
        const b = s.pdfBox?.blockBox;
        if (!b) continue;
        const dx = xPct < b.x ? b.x - xPct : xPct > b.x + b.w ? xPct - (b.x + b.w) : 0;
        const dy = yPct < b.y ? b.y - yPct : yPct > b.y + b.h ? yPct - (b.y + b.h) : 0;
        const dist = dx * dx + dy * dy * 2.5;
        if (dist < bestDist) {
          bestDist = dist;
          bestBlockIdx = s.blockIdx;
        }
      }
      if (bestBlockIdx !== null) {
        if (bestDist > 140) return -1; // Ignore stray clicks far in blank margins
        blockSents = sentences.filter((s) => s.blockIdx === bestBlockIdx);
      }
    }

    if (!blockSents.length) return -1;
    if (blockSents.length === 1) return blockSents[0].idx;

    const blkBox = blockSents[0].pdfBox?.blockBox;
    const estLines = blockSents[0].pdfBox?.estLines || 1;
    const totalChars = blockSents[0].totalBlockChars || 1;
    if (!blkBox || blkBox.h <= 0) return blockSents[0].idx;

    const relY = Math.max(0, Math.min(0.999, (yPct - blkBox.y) / blkBox.h));
    const relX = Math.max(0, Math.min(0.999, (xPct - blkBox.x) / Math.max(1, blkBox.w)));
    const clickedLine = Math.floor(relY * estLines);
    const approxRatio = Math.max(0, Math.min(0.999, (clickedLine + relX) / estLines));
    const approxChar = approxRatio * totalChars;

    const exact = blockSents.find((s) => approxChar >= s.charStart && approxChar <= s.charEnd);
    if (exact) return exact.idx;

    let closest = blockSents[0];
    let minGap = Infinity;
    for (const s of blockSents) {
      const mid = 0.5 * (s.charStart + s.charEnd);
      const gap = Math.abs(approxChar - mid);
      if (gap < minGap) {
        minGap = gap;
        closest = s;
      }
    }
    return closest.idx;
  }

  function bindSurfaceClickToStart(r) {
    const prose = document.querySelector('.shell .prose');
    if (prose && !prose.__folioListenBound) {
      prose.__folioListenBound = true;
      prose.addEventListener(
        'click',
        (e) => {
          if (!session.active && !e.altKey) return;
          if (hasActiveTextSelection()) return;
          if (e.target.closest('button, a, input, select, textarea, [data-listen-ignore]')) return;

          const sents = session.active ? session.sentences : extractPageSentences(r).sentences;
          const idx = resolveProseSentenceAtPoint(e.clientX, e.clientY, e.target, sents);
          if (idx < 0) return;

          e.preventDefault();
          e.stopPropagation();
          if (!session.active) startListening(idx);
          else jumpToSentence(idx, true);
        },
        true
      );
    }

    const pageEl = document.querySelector('.shell .page');
    if (pageEl && !pageEl.__folioListenBound) {
      pageEl.__folioListenBound = true;
      pageEl.addEventListener(
        'click',
        (e) => {
          if (!session.active && !e.altKey) return;
          if (hasActiveTextSelection()) return;
          if (e.target.closest('a, input, select, textarea, [data-listen-ignore]')) return;
          // Allow non-.para-hit buttons injected by other tools (e.g. annotation popovers) to function normally
          const btn = e.target.closest('button');
          if (btn && !btn.classList.contains('para-hit')) return;

          const sents = session.active ? session.sentences : extractPageSentences(r).sentences;
          const idx = resolvePdfSentenceAtPoint(pageEl, e.clientX, e.clientY, e.target, sents);
          if (idx < 0) return;

          e.preventDefault();
          e.stopPropagation();
          if (!session.active) startListening(idx);
          else jumpToSentence(idx, true);
        },
        true
      );
    }
  }

  /* ==================== READER RERENDER WIRING ==================== */
  function wireListening(passedR) {
    const r = getReader(passedR);
    if (!r || !r.book || !r.chapter || !document.querySelector('.shell')) {
      if (session.active) stopListening();
      return;
    }

    syncThemeAttr();
    bindSurfaceClickToStart(r);

    const btn = document.getElementById('listenBook');
    if (btn) {
      btn.onclick = () => {
        if (session.active) stopListening({ handoff: true });
        else startListening();
      };
    }

    // When not actively listening, preserve any resting visual handoff on same-page rerender
    if (!session.active) {
      updateToolbarButton();
      const rm = session.restingMeta;
      if (
        rm &&
        restingTimer &&
        rm.bookId === r.book.id &&
        rm.chapterId === r.chapter.id &&
        rm.page === r.page &&
        rm.clean === Boolean(r.clean)
      ) {
        const extracted = extractPageSentences(r);
        if (extracted.sentences.length) {
          const idx = matchSentenceBySnippet(extracted.sentences, rm.idx, rm.snippet);
          applyHighlight(extracted.sentences[idx], 'resting');
        }
      } else if (!restingTimer) {
        clearAllHighlights(false);
      }
      return;
    }

    // Guard against unannounced book or chapter switch
    if (session.bookId !== r.book.id || session.chapterId !== r.chapter.id) {
      stopListening();
      updateToolbarButton();
      return;
    }

    document.querySelector('.shell')?.classList.add('is-listening');
    const currentLang = getCurrentLang();

    // 1. Page changed (auto-advance vs step-back vs manual page turn)
    if (session.page !== r.page) {
      const isAutoAdvance = session.autoAdvancingTo === r.page;
      const isStepBack = session.steppingBackToPage === r.page;
      session.autoAdvancingTo = null;
      session.steppingBackToPage = null;

      cancelPlayback(true);
      session.page = r.page;
      session.lang = currentLang;
      session.endedAtStopPage = false;
      session.statusNote = '';
      session.followDetached = false;
      session.activeSnippet = '';
      session.pendingLangRatio = null;

      const extracted = extractPageSentences(r);
      session.pageStatus = extracted.status;
      session.sentences = extracted.sentences;

      if (extracted.status === 'ready' && extracted.sentences.length) {
        session.pendingStepBackToEnd = false;
        session.needsSavedResolve = false;
        if (isAutoAdvance) {
          session.idx = 0;
        } else if (isStepBack) {
          session.idx = extracted.sentences.length - 1;
        } else {
          const saved = getSavedPosition(r.book.id, r.chapter.id, r.page);
          session.idx = saved
            ? matchSentenceBySnippet(extracted.sentences, saved.idx, saved.snippet)
            : 0;
        }
        const sent = extracted.sentences[session.idx];
        session.activeSnippet = normalizeSnippet(sent?.text);
        applyHighlight(sent, 'current');
        mountOrUpdateDock(r);
        updateToolbarButton();
        if (session.playing) speakActiveSentence();
      } else {
        session.idx = 0;
        session.pendingStepBackToEnd = isStepBack;
        session.needsSavedResolve = !isAutoAdvance && !isStepBack;
        if (extracted.status === 'empty' || extracted.status === 'ocr_needed') {
          session.playing = false;
        }
        clearAllHighlights(false);
        mountOrUpdateDock(r);
        updateToolbarButton();
      }
      return;
    }

    // 2. Language changed on the same page (English <-> Indian language)
    if (session.lang !== currentLang) {
      const prevRatio =
        session.sentences.length > 1 ? session.idx / (session.sentences.length - 1) : 0;
      cancelPlayback(true);
      session.lang = currentLang;
      session.pendingLangRatio = prevRatio;
      session.activeSnippet = '';
      session.endedAtStopPage = false;
      session.statusNote = '';

      const extracted = extractPageSentences(r);
      session.pageStatus = extracted.status;
      session.sentences = extracted.sentences;

      if (extracted.status === 'ready' && extracted.sentences.length) {
        session.idx = Math.max(
          0,
          Math.min(
            extracted.sentences.length - 1,
            Math.round(prevRatio * (extracted.sentences.length - 1))
          )
        );
        session.pendingLangRatio = null;
        const sent = extracted.sentences[session.idx];
        session.activeSnippet = normalizeSnippet(sent?.text);
        applyHighlight(sent, 'current');
        mountOrUpdateDock(r);
        updateToolbarButton();
        if (session.playing) speakActiveSentence();
      } else {
        clearAllHighlights(false);
        mountOrUpdateDock(r);
        updateToolbarButton();
      }
      return;
    }

    // 3. Same-page, same-language rerender (Clean<->PDF toggle, async blocks/reflow arrival, theme/size, unfold)
    const hadSentencesBefore = session.sentences.length > 0;
    const extracted = extractPageSentences(r);
    session.pageStatus = extracted.status;
    session.sentences = extracted.sentences;

    if (extracted.status !== 'ready' || !extracted.sentences.length) {
      if (extracted.status === 'empty' || extracted.status === 'ocr_needed') {
        cancelPlayback(true);
        session.playing = false;
      }
      clearAllHighlights(false);
      mountOrUpdateDock(r);
      updateToolbarButton();
      return;
    }

    if (!hadSentencesBefore) {
      if (session.pendingStepBackToEnd) {
        session.idx = extracted.sentences.length - 1;
      } else if (session.pendingLangRatio !== null) {
        session.idx = Math.round(session.pendingLangRatio * (extracted.sentences.length - 1));
      } else if (session.needsSavedResolve) {
        session.idx = resolveInitialSentenceIndex(r, extracted.sentences);
      } else {
        session.idx = Math.max(0, Math.min(extracted.sentences.length - 1, session.idx));
      }
      session.pendingStepBackToEnd = false;
      session.pendingLangRatio = null;
      session.needsSavedResolve = false;
    } else {
      session.idx = matchSentenceBySnippet(
        extracted.sentences,
        session.idx,
        session.activeSnippet
      );
    }

    const activeSent = extracted.sentences[session.idx];
    session.activeSnippet = normalizeSnippet(activeSent?.text);
    applyHighlight(activeSent, 'current');
    mountOrUpdateDock(r);
    updateToolbarButton();

    if (session.playing && !session.isCurrentlySpeaking && !session.endedAtStopPage) {
      speakActiveSentence();
    }
  }

  /* ==================== GLOBAL INTERRUPTIONS, SCROLL, RESIZE & KEYBOARD ==================== */
  document.addEventListener(
    'click',
    (e) => {
      // Pause book read-aloud if reader triggers margin recap/unfold audio or dictation mic
      if (
        session.active &&
        session.playing &&
        e.target.closest?.('#listenRecapBtn, #listenUnfoldBtn, #listenUnfoldMobBtn, #speakBtn')
      ) {
        pauseListening();
        return;
      }
      // Clear resting handoff mark smoothly once reader clicks elsewhere to interact
      if (!session.active && restingTimer && !e.target.closest?.('#listenBook')) {
        clearTimeout(restingTimer);
        restingTimer = null;
        session.restingMeta = null;
        clearAllHighlights(false);
      }
    },
    true
  );

  window.addEventListener(
    'scroll',
    () => {
      if (!session.active || !session.sentences.length) return;
      if (Date.now() < ignoreScrollUntil) return;
      const sent = session.sentences[session.idx];
      if (!sent) return;
      const visible = isSentenceInViewport(sent);
      if (!visible && session.follow && !session.followDetached) {
        session.followDetached = true;
        updateDockUI();
      } else if (visible && session.followDetached) {
        session.followDetached = false;
        updateDockUI();
      }
    },
    { passive: true }
  );

  let resizeRaf = 0;
  window.addEventListener(
    'resize',
    () => {
      if (!session.active && !restingTimer) return;
      cancelAnimationFrame(resizeRaf);
      resizeRaf = requestAnimationFrame(() => {
        if (session.active && session.sentences[session.idx]) {
          applyHighlight(session.sentences[session.idx], 'current');
        }
      });
    },
    { passive: true }
  );

  document.addEventListener('keydown', (e) => {
    if (!session.active) return;
    const dlg = document.getElementById('dialog');
    if (dlg?.open) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target.matches?.('input, textarea, select, [contenteditable="true"]')) return;

    if (e.key === ' ') {
      const focused = document.activeElement;
      const onInteractive =
        focused &&
        focused !== document.body &&
        focused !== document.documentElement &&
        focused.matches?.('button, a, [role="button"], select, input, textarea');
      if (!onInteractive) {
        e.preventDefault();
        togglePlayPause();
      }
    } else if (e.key === '[') {
      e.preventDefault();
      stepSentence(-1);
    } else if (e.key === ']') {
      e.preventDefault();
      stepSentence(1);
    }
  });

  window.addEventListener('pagehide', () => stopListening());
  window.addEventListener('beforeunload', () => stopListening());

  if (hasSpeechSynthesis()) {
    try {
      window.speechSynthesis.getVoices();
    } catch (_) {}
  }

  window.wireListening = wireListening;
  window.stopListening = stopListening;
})();
