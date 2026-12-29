// Accessible Table of Contents, Jump to Page, In-Book Search, and Non-Destructive Preview.
(() => {
const WORD_CHAR_RE = /[\p{L}\p{N}\p{M}_]/u;
const QUOTE_FOLD_RE = /[\u2018\u2019\u201c\u201d\u2010\u2011]/g;
const QUOTE_MAP = { '\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"', '\u2010': '-', '\u2011': '-' };
const LIGATURE_RE = /[\ufb00-\ufb06]/g;
const LIGATURE_MAP = { '\ufb00': 'ff', '\ufb01': 'fi', '\ufb02': 'fl', '\ufb03': 'ffi', '\ufb04': 'ffl', '\ufb05': 'st', '\ufb06': 'st' };
const PHRASE_STOPWORDS = new Set(['a', 'an', 'the', 'to', 'of', 'in', 'on', 'at', 'for', 'by', 'with', 'is', 'it', 'be', 'as', 'or', 'and']);
const canHighlight = () => Boolean(window.CSS?.highlights && window.Highlight);
const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const isTouch = () => matchMedia('(pointer: coarse)').matches;

const foldQuotes = s => String(s || '').replace(QUOTE_FOLD_RE, ch => QUOTE_MAP[ch] || ch);
const normLigatures = s => String(s || '').replace(LIGATURE_RE, ch => LIGATURE_MAP[ch] || ch).replace(/\u00ad/g, '');
const escRegex = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const normNFC = s => normLigatures(String(s || '').normalize('NFC'));
const minLabel = (book, mins) => typeof pacedMinutes === 'function' ? pacedMinutes(book, mins) : mins;

function maxBookPage(book, r){
  const chMax = (book?.chapters || []).reduce((m, c) => Math.max(m, Number(c.end_page || 0)), 0);
  return Math.max(1, Number(book?.pages || 0), chMax, Number(r?.page || 1));
}

function chapterForPage(book, page){
  const chs = book?.chapters || [];
  const exact = chs.find(c => page >= Number(c.start_page) && page <= Number(c.end_page));
  if(exact) return exact;
  if(!chs.length) return null;
  return page < Number(chs[0].start_page) ? chs[0] : chs[chs.length - 1];
}

function pageRangeText(a, b){
  return a === b ? 'p. ' + a : `pp. ${a}–${b}`;
}

function prevChar(str, idx){
  if(idx <= 0) return '';
  const cp = str.codePointAt(idx - 1);
  // Handle UTF-16 surrogate pair cleanly.
  if(cp >= 0xdc00 && cp <= 0xdfff && idx >= 2) return String.fromCodePoint(str.codePointAt(idx - 2));
  return str[idx - 1];
}

function nextChar(str, idx){
  if(idx >= str.length) return '';
  return String.fromCodePoint(str.codePointAt(idx));
}

function literalMatchesIn(text, terms, phraseOnly){
  if(!text || !terms?.length) return [];
  const folded = foldQuotes(text);
  const foldedTerms = terms.map(t => foldQuotes(normNFC(t))).filter(Boolean);
  if(!foldedTerms.length) return [];

  const patterns = [];
  if(foldedTerms.length >= 2){
    patterns.push(foldedTerms.map(escRegex).join('\\s+'));
  }
  if(!phraseOnly || foldedTerms.length === 1){
    const uniq = [...new Set(foldedTerms)].sort((a, b) => b.length - a.length);
    for(const t of uniq) patterns.push(escRegex(t));
  }
  if(!patterns.length) return [];

  let re;
  try { re = new RegExp(patterns.join('|'), 'giu'); }
  catch { return []; }

  const out = [];
  let m;
  while((m = re.exec(folded)) !== null){
    const matchStr = m[0];
    if(!matchStr){ re.lastIndex++; continue; }
    const start = m.index;
    const end = start + matchStr.length;
    const chars = Array.from(matchStr);
    const first = chars[0];
    const last = chars[chars.length - 1];
    if(WORD_CHAR_RE.test(first) && start > 0 && WORD_CHAR_RE.test(prevChar(folded, start))){
      re.lastIndex = start + 1;
      continue;
    }
    if(WORD_CHAR_RE.test(last) && end < folded.length && WORD_CHAR_RE.test(nextChar(folded, end))){
      re.lastIndex = start + 1;
      continue;
    }
    out.push([start, end]);
  }
  return out;
}

function textMatchesAllTerms(text, terms, phraseOnly){
  if(!text || !terms?.length) return false;
  const folded = foldQuotes(normNFC(text));
  const foldedTerms = terms.map(t => foldQuotes(normNFC(t))).filter(Boolean);
  if(phraseOnly && foldedTerms.length >= 2){
    return literalMatchesIn(folded, foldedTerms, true).length > 0;
  }
  return foldedTerms.every(t => literalMatchesIn(folded, [t], false).length > 0);
}

function clearPaintedHighlights(){
  if(canHighlight()){
    CSS.highlights.delete('folio-find');
    CSS.highlights.delete('folio-find-current');
  }
  document.querySelectorAll('.prose .find-para-hit').forEach(el => el.classList.remove('find-para-hit'));
  document.querySelectorAll('.reading .page .find-pdf-hl').forEach(el => el.remove());
}

function scrollToRect(rect){
  if(!rect || (!rect.height && !rect.width)) return;
  const targetY = window.scrollY + rect.top - Math.max(96, window.innerHeight * 0.34);
  window.scrollTo({ top: Math.max(0, targetY), behavior: reducedMotion() ? 'auto' : 'smooth' });
}

function snapshotOrigin(r){
  return {
    chapter: r.chapter,
    page: r.page,
    firstPage: r.firstPage,
    stopPage: r.stopPage,
    clean: r.clean,
    recapOpen: r.recapOpen,
    recapData: r.recapData,
    source: r.source,
  };
}

function loadPageData(r){
  fetchPageBlocks(r.page);
  if(r.clean){
    fetchReflow();
    if(state.readLang !== 'en-IN') fetchPageTranslation(r.page, state.readLang);
  }
}

function stopReaderMedia(r){
  if(typeof interruptPace === 'function') interruptPace(r);
  if(typeof stopListening === 'function') stopListening();
  if(typeof stopRecapAudio === 'function') stopRecapAudio();
  if(typeof closeUnfoldedMargin === 'function') closeUnfoldedMargin();
}

/* ---------- Non-destructive Search Preview & Navigation ---------- */

function previewSearchHit(r, hit, findData, hitIndex){
  if(!r || !hit) return;
  const targetCh = r.book.chapters.find(c => c.id === hit.chapter_id) || chapterForPage(r.book, hit.page) || r.chapter;
  const targetPage = Math.max(1, Math.min(maxBookPage(r.book, r), Number(hit.page)));
  const samePlace = targetCh.id === r.chapter.id && targetPage === r.page;

  r._find = {
    query: findData.query,
    terms: findData.terms || [],
    phraseOnly: Boolean(findData.phrase_only),
    hits: findData.hits || [],
    total: Number(findData.total || 0),
    truncated: Boolean(findData.truncated),
    source: findData.source || 'fts5',
    needsOcr: Boolean(findData.needs_ocr),
    hitIndex: typeof hitIndex === 'number' ? hitIndex : -1,
    scrolledKey: '',
    locateCache: r._find?.locateCache || {},
  };

  if(!samePlace || r._findPreview){
    if(!r._findPreview){
      r._findPreview = snapshotOrigin(r);
    }
    r._jumpReturn = null;
    r.source = { kind: 'find', block_idx: -1 };
    if(targetCh.id !== r.chapter.id){
      r.chapter = targetCh;
      r.recapOpen = false;
      r.recapData = null;
    } else {
      r.recapOpen = false;
    }
    r.page = targetPage;
    r.firstPage = targetPage;
    r.stopPage = targetCh.end_page;
  }

  stopReaderMedia(r);
  if(dialog.open) dialog.close();
  render();
  if(!samePlace) scrollTo(0, 0);
  loadPageData(r);
}

function stepPreviewHit(r, delta){
  const f = r?._find;
  if(!f?.hits?.length) return;
  const cur = f.hitIndex >= 0 ? f.hitIndex : f.hits.findIndex(h => h.page === r.page);
  const base = cur >= 0 ? cur : 0;
  const nextIdx = (base + delta + f.hits.length) % f.hits.length;
  previewSearchHit(r, f.hits[nextIdx], {
    query: f.query,
    terms: f.terms,
    phrase_only: f.phraseOnly,
    hits: f.hits,
    total: f.total,
    truncated: f.truncated,
    source: f.source,
    needs_ocr: f.needsOcr,
  }, nextIdx);
}

function returnFromPreview(r){
  const origin = r?._findPreview;
  if(!origin) return;
  stopReaderMedia(r);
  r.chapter = origin.chapter;
  r.page = origin.page;
  r.firstPage = origin.firstPage;
  r.stopPage = origin.stopPage;
  r.recapOpen = origin.recapOpen;
  r.recapData = origin.recapData;
  r.source = origin.source;
  r._findPreview = null;
  r._find = null;
  r._jumpReturn = null;
  clearPaintedHighlights();
  if(dialog.open) dialog.close();
  render();
  scrollTo(0, 0);
  loadPageData(r);
}

function readFromHere(r){
  if(!r || !r._findPreview) return;
  const inRange = r.page >= r.chapter.start_page && r.page <= r.chapter.end_page;
  r._findPreview = null;
  r._jumpReturn = null;
  r.source = null;
  r.firstPage = r.page;
  r.stopPage = r.chapter.end_page;
  if(inRange && !r.chapter.completed_at && !r.review){
    r.chapter.last_read_page = r.page;
    persistPageProgress(r.chapter.id, r.page);
  }
  render();
  toast('Reading from p. ' + r.page + '.');
}

function clearFindMarks(r){
  if(!r) return;
  r._find = null;
  clearPaintedHighlights();
  render();
}

function jumpToLocation(r, targetCh, targetPage){
  if(!r || !targetCh) return;
  const maxP = maxBookPage(r.book, r);
  const clamped = Math.max(1, Math.min(maxP, Number(targetPage)));
  const samePlace = targetCh.id === r.chapter.id && clamped === r.page;
  if(samePlace){
    if(dialog.open) dialog.close();
    return;
  }

  stopReaderMedia(r);
  // If already in search preview, stay in preview and keep protecting the reader's original progress!
  if(r._findPreview){
    if(targetCh.id !== r.chapter.id){
      r.chapter = targetCh;
      r.recapOpen = false;
      r.recapData = null;
    }
    r.page = clamped;
    r.firstPage = clamped;
    r.stopPage = targetCh.end_page;
    if(dialog.open) dialog.close();
    render();
    scrollTo(0, 0);
    loadPageData(r);
    return;
  }

  if(!r._jumpReturn){
    r._jumpReturn = snapshotOrigin(r);
  }
  if(!r.source && !r.chapter.completed_at && !r.review && r.page >= r.chapter.start_page && r.page <= r.chapter.end_page){
    r.chapter.last_read_page = r.page;
  }
  if(targetCh.id !== r.chapter.id){
    r.chapter = targetCh;
    r.recapOpen = false;
    r.recapData = null;
  }
  r.page = clamped;
  r.firstPage = clamped;
  r.stopPage = targetCh.end_page;
  const inRange = clamped >= targetCh.start_page && clamped <= targetCh.end_page;
  if(inRange && !r.source && !targetCh.completed_at && !r.review){
    targetCh.last_read_page = clamped;
    persistPageProgress(targetCh.id, clamped);
  }
  if(dialog.open) dialog.close();
  render();
  scrollTo(0, 0);
  loadPageData(r);
}

function returnFromJump(r){
  const prev = r?._jumpReturn;
  if(!prev) return;
  stopReaderMedia(r);
  r.chapter = prev.chapter;
  r.page = prev.page;
  r.firstPage = prev.firstPage;
  r.stopPage = prev.stopPage;
  r.recapOpen = prev.recapOpen;
  r.recapData = prev.recapData;
  r._jumpReturn = null;
  const inRange = r.page >= r.chapter.start_page && r.page <= r.chapter.end_page;
  if(inRange && !r.source && !r.chapter.completed_at && !r.review){
    r.chapter.last_read_page = r.page;
    persistPageProgress(r.chapter.id, r.page);
  }
  render();
  scrollTo(0, 0);
  loadPageData(r);
}

/* ---------- Painting & Scrolling Matches in Reader (Clean Text + PDF) ---------- */

function collectCleanMatches(nodes, terms, phraseOnly){
  const ranges = [];
  const fallbackEls = [];
  for(const el of nodes){
    const textNodes = [];
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node;
    let offset = 0;
    while((node = walk.nextNode())){
      const val = node.nodeValue || '';
      if(!val) continue;
      textNodes.push({ node, start: offset, end: offset + val.length });
      offset += val.length;
    }
    if(!textNodes.length) continue;
    const fullText = textNodes.map(t => t.node.nodeValue || '').join('');
    const spans = literalMatchesIn(fullText, terms, phraseOnly);
    if(!spans.length) continue;
    fallbackEls.push(el);
    if(canHighlight()){
      for(const [s, e] of spans){
        const startRec = textNodes.find(t => s >= t.start && s < t.end);
        const endRec = textNodes.find(t => e > t.start && e <= t.end);
        if(!startRec || !endRec) continue;
        const range = document.createRange();
        range.setStart(startRec.node, s - startRec.start);
        range.setEnd(endRec.node, e - endRec.start);
        ranges.push(range);
      }
    }
  }
  return { ranges, fallbackEls };
}

function paintCleanMatches(r){
  const f = r._find;
  const prose = document.querySelector('.reading .prose');
  if(!prose || !f?.terms?.length) return;
  const nodes = prose.querySelectorAll('.prose-heading, .prose-para, .prose-para-static');
  if(!nodes.length) return;

  let res;
  if(f.terms.length >= 2){
    // Highlight only the exact phrase whenever it exists on the page (never stray "a", "to", "said").
    res = collectCleanMatches(nodes, f.terms, true);
    if(!res.ranges.length && !res.fallbackEls.length && !f.phraseOnly){
      const contentTerms = f.terms.length >= 3
        ? f.terms.filter(t => !PHRASE_STOPWORDS.has(t.toLowerCase()))
        : f.terms;
      res = collectCleanMatches(nodes, contentTerms.length ? contentTerms : f.terms, false);
    }
  } else {
    res = collectCleanMatches(nodes, f.terms, false);
  }
  const { ranges, fallbackEls } = res;

  if(canHighlight() && ranges.length){
    const primary = new Highlight(ranges[0]);
    primary.priority = 3;
    CSS.highlights.set('folio-find-current', primary);
    if(ranges.length > 1){
      const rest = new Highlight(...ranges.slice(1));
      rest.priority = 2;
      CSS.highlights.set('folio-find', rest);
    }
  } else if(!canHighlight()){
    fallbackEls.forEach(el => el.classList.add('find-para-hit'));
  }

  const scrollKey = `clean:${r.page}:${f.query}`;
  if(f.scrolledKey !== scrollKey && (ranges.length || fallbackEls.length)){
    f.scrolledKey = scrollKey;
    requestAnimationFrame(() => {
      if(state.reader !== r || state.view !== 'reader') return;
      if(ranges.length){
        const rect = ranges[0].getBoundingClientRect();
        if(rect.height > 0){ scrollToRect(rect); return; }
      }
      if(fallbackEls.length){
        fallbackEls[0].scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth', block: 'center' });
      }
    });
  }
}

function renderPdfOverlays(r, sheet, boxes, scrollKey){
  sheet.querySelectorAll('.find-pdf-hl').forEach(el => el.remove());
  if(!boxes.length) return;
  const anchor = sheet.querySelector('.para-hit');
  const els = boxes.map((b, idx) => {
    const el = document.createElement('i');
    el.className = 'find-pdf-hl' + (idx === 0 ? ' is-current' : '');
    el.setAttribute('aria-hidden', 'true');
    const left = Math.max(0, b.x - 0.5);
    const top = Math.max(0, b.y - 0.35);
    const width = Math.min(100 - left, b.w + 1.0);
    const height = Math.min(100 - top, b.h + 0.7);
    el.style.cssText = `left:${left}%;top:${top}%;width:${width}%;height:${height}%`;
    sheet.insertBefore(el, anchor || null);
    return el;
  });

  const f = r._find;
  if(f && f.scrolledKey !== scrollKey && els.length){
    const doScroll = () => {
      if(state.reader !== r || state.view !== 'reader' || !els[0].isConnected) return;
      if(f.scrolledKey === scrollKey) return;
      const rect = els[0].getBoundingClientRect();
      if(rect.height > 0){
        f.scrolledKey = scrollKey;
        scrollToRect(rect);
      }
    };
    const img = sheet.querySelector('.page-sheet');
    if(img && (!img.complete || img.naturalHeight === 0)){
      img.addEventListener('load', () => requestAnimationFrame(doScroll), { once: true });
    } else {
      requestAnimationFrame(doScroll);
    }
  }
}

function paintPdfMatches(r){
  const f = r._find;
  const sheet = document.querySelector('.reading .page');
  if(!sheet || !f?.terms?.length) return;

  const pb = r.pageBlocks?.[r.page];
  if(!pb) return; // fetchPageBlocks will re-render and call wireFind once loaded.

  const scrollKey = `pdf:${r.page}:${f.query}`;
  const blocks = pb.blocks || [];
  let matched = f.terms.length >= 2
    ? blocks.filter(b => textMatchesAllTerms(b.text, f.terms, true))
    : [];
  if(!matched.length && (!f.phraseOnly || f.terms.length === 1)){
    matched = blocks.filter(b => textMatchesAllTerms(b.text, f.terms, false));
  }
  if(!matched.length && f.terms.length > 1 && !f.phraseOnly){
    const contentTerms = f.terms.length >= 3
      ? f.terms.filter(t => !PHRASE_STOPWORDS.has(t.toLowerCase()))
      : f.terms;
    const eff = contentTerms.length ? contentTerms : f.terms;
    matched = blocks.filter(b => literalMatchesIn(b.text, eff, false).length > 0);
  }
  if(matched.length){
    renderPdfOverlays(r, sheet, matched, scrollKey);
    return;
  }

  // Fallback for hits outside body blocks (e.g. chapter headings, code blocks, short lines).
  if(r.book.needs_ocr) return;
  const locKey = `${r.page}:${f.query}:${f.phraseOnly ? 1 : 0}`;
  const cached = f.locateCache[locKey];
  if(Array.isArray(cached)){
    if(cached.length) renderPdfOverlays(r, sheet, cached, scrollKey);
    return;
  }
  if(cached === 'loading') return;
  f.locateCache[locKey] = 'loading';
  const pageNum = r.page;
  const queryStr = f.query;
  const locateQ = f.phraseOnly ? `"${queryStr}"` : queryStr;
  api(`/api/books/${encodeURIComponent(r.book.id)}/locate?page=${pageNum}&q=${encodeURIComponent(locateQ)}`)
    .then(res => {
      const rects = Array.isArray(res?.rects) ? res.rects : [];
      f.locateCache[locKey] = rects;
      if(state.reader === r && state.view === 'reader' && !r.clean && r.page === pageNum && r._find?.query === queryStr){
        const liveSheet = document.querySelector('.reading .page');
        if(liveSheet && rects.length) renderPdfOverlays(r, liveSheet, rects, scrollKey);
      }
    })
    .catch(() => { f.locateCache[locKey] = []; });
}

/* ---------- Reader Bar Injection (`wireFind`) ---------- */

function wireFind(r){
  clearPaintedHighlights();
  document.querySelectorAll('.find-bar, .find-bottom-actions').forEach(el => el.remove());
  if(!r || state.view !== 'reader') return;

  // Fix pager text gracefully if previewing a front-matter page before chapter 1 starts.
  if(r.page < r.chapter.start_page){
    const pgSpan = document.querySelector('.tool .pager > span');
    if(pgSpan) pgSpan.textContent = 'Page ' + r.page;
  }

  const caption = document.querySelector('.reading .reader-caption');
  const col = caption?.parentElement || document.querySelector('.reading > div');

  if(r._findPreview){
    const origin = r._findPreview;
    const f = r._find;
    if(caption){
      const span = caption.querySelector('span');
      if(span) span.textContent = 'Search preview · from p. ' + origin.page;
    }

    const totalHits = f?.hits?.length || 0;
    const curHitIdx = totalHits
      ? (f.hitIndex >= 0 && f.hits[f.hitIndex]?.page === r.page
          ? f.hitIndex
          : f.hits.findIndex(h => h.page === r.page))
      : -1;
    const shortQ = f?.query ? (f.query.length > 26 ? f.query.slice(0, 24).trimEnd() + '…' : f.query) : '';
    const labelHtml = f?.query
      ? (curHitIdx >= 0
          ? `Match <strong>${curHitIdx + 1} of ${totalHits}${f.truncated ? '+' : ''}</strong> for “${esc(shortQ)}”`
          : `Previewing <strong>p. ${r.page}</strong> · “${esc(shortQ)}”`)
      : `Previewing <strong>p. ${r.page}</strong>`;

    if(col){
      const bar = document.createElement('div');
      bar.className = 'find-bar is-preview';
      bar.setAttribute('role', 'region');
      bar.setAttribute('aria-label', 'Search preview');
      bar.innerHTML = `
        <div class="find-bar-info">
          <span class="find-bar-label">${labelHtml}</span>
          ${totalHits > 1 ? `<span class="find-stepper">
            <button type="button" class="find-step-btn" id="findPrevHit" aria-label="Previous match">${icon('left')}</button>
            <button type="button" class="find-step-btn" id="findNextHit" aria-label="Next match">${icon('right')}</button>
          </span>` : ''}
          ${f?.query ? '<button type="button" class="link" id="findReopenBtn">Results</button>' : ''}
        </div>
        <div class="find-bar-actions">
          <button type="button" class="link find-back-btn" id="findBackBtn">${icon('back')}Back to p. ${origin.page}</button>
          <button type="button" class="find-commit-btn" id="findReadHereBtn">Read from here</button>
        </div>`;
      if(caption) caption.insertAdjacentElement('afterend', bar);
      else col.prepend(bar);

      bar.querySelector('#findPrevHit')?.addEventListener('click', () => stepPreviewHit(r, -1));
      bar.querySelector('#findNextHit')?.addEventListener('click', () => stepPreviewHit(r, 1));
      bar.querySelector('#findReopenBtn')?.addEventListener('click', () => openContents(r, true));
      bar.querySelector('#findBackBtn')?.addEventListener('click', () => returnFromPreview(r));
      bar.querySelector('#findReadHereBtn')?.addEventListener('click', () => readFromHere(r));
    }

    // Replace #backFromSource ("Back to library") in the bottom row with preview controls.
    const bottomBack = document.querySelector('.reading .bottom #backFromSource');
    if(bottomBack){
      const wrap = document.createElement('div');
      wrap.className = 'find-bottom-actions';
      wrap.innerHTML = `
        <button type="button" class="link" id="findBottomBack">${icon('back')}Back to p. ${origin.page}</button>
        <button type="button" class="primary" id="findBottomCommit">Read from here ${icon('arrow')}</button>`;
      bottomBack.replaceWith(wrap);
      wrap.querySelector('#findBottomBack')?.addEventListener('click', () => returnFromPreview(r));
      wrap.querySelector('#findBottomCommit')?.addEventListener('click', () => readFromHere(r));
    }
  } else if(r._jumpReturn && (r._jumpReturn.page !== r.page || r._jumpReturn.chapter.id !== r.chapter.id)){
    const prev = r._jumpReturn;
    if(col){
      const bar = document.createElement('div');
      bar.className = 'find-bar is-jump';
      bar.setAttribute('role', 'region');
      bar.setAttribute('aria-label', 'Return to previous page');
      bar.innerHTML = `
        <div class="find-bar-info">
          <button type="button" class="link find-back-btn" id="findJumpBackBtn">${icon('back')}Back to p. ${prev.page}</button>
          <span class="find-bar-label">${esc(cleanChapterTitle(prev.chapter.title))}</span>
        </div>
        <button type="button" class="find-dismiss-btn" id="findJumpDismiss" aria-label="Dismiss return bar">${icon('x')}</button>`;
      if(caption) caption.insertAdjacentElement('afterend', bar);
      else col.prepend(bar);
      bar.querySelector('#findJumpBackBtn')?.addEventListener('click', () => returnFromJump(r));
      bar.querySelector('#findJumpDismiss')?.addEventListener('click', () => { r._jumpReturn = null; bar.remove(); });
    }
  } else if(r._find?.terms?.length && col){
    const shortQ = r._find.query.length > 28 ? r._find.query.slice(0, 26).trimEnd() + '…' : r._find.query;
    const bar = document.createElement('div');
    bar.className = 'find-bar is-marks';
    bar.setAttribute('role', 'region');
    bar.setAttribute('aria-label', 'Search highlights');
    bar.innerHTML = `
      <div class="find-bar-info">
        <span class="find-bar-label">Highlighting <strong>“${esc(shortQ)}”</strong></span>
        <button type="button" class="link" id="findReopenBtn">Results</button>
      </div>
      <button type="button" class="find-dismiss-btn" id="findClearMarksBtn" aria-label="Clear search highlights">${icon('x')}</button>`;
    if(caption) caption.insertAdjacentElement('afterend', bar);
    else col.prepend(bar);
    bar.querySelector('#findReopenBtn')?.addEventListener('click', () => openContents(r, true));
    bar.querySelector('#findClearMarksBtn')?.addEventListener('click', () => clearFindMarks(r));
  }

  if(r._find?.terms?.length){
    if(document.querySelector('.reading .prose')) paintCleanMatches(r);
    else if(document.querySelector('.reading .page')) paintPdfMatches(r);
  }
}

/* ---------- Accessible Contents & Find Dialog (`openContents`) ---------- */

function highlightFilterTitle(title, needle){
  if(!needle) return esc(title);
  const idx = title.toLowerCase().indexOf(needle.toLowerCase());
  if(idx < 0) return esc(title);
  return esc(title.slice(0, idx)) + '<mark>' + esc(title.slice(idx, idx + needle.length)) + '</mark>' + esc(title.slice(idx + needle.length));
}

function renderHitParts(hit){
  if(Array.isArray(hit.parts) && hit.parts.length){
    return hit.parts.map(p => p.m ? `<mark>${esc(p.t)}</mark>` : esc(p.t)).join('');
  }
  return esc(hit.snippet || '');
}

function openContents(readerArg, search = false){
  const r = readerArg || state.reader;
  if(!r?.book) return;
  const book = r.book;
  const chapters = book.chapters || [];
  const totalPages = maxBookPage(book, r);
  const origin = r._findPreview;
  const anchorPage = origin ? origin.page : r.page;
  const anchorCh = origin ? origin.chapter : r.chapter;
  const pct = Math.max(1, Math.min(100, Math.round((anchorPage / totalPages) * 100)));
  const activeTab = search ? 'find' : 'toc';

  const metaLeft = origin
    ? `Previewing p. ${r.page} · Your place p. ${origin.page} of ${totalPages}`
    : `Page ${r.page} of ${totalPages} · Chapter ${r.chapter.idx} of ${chapters.length}`;

  showDialog(book.title, `
    <section class="book-nav">
      <div class="nav-meta">
        <span>${esc(metaLeft)}</span>
        ${origin ? `<button type="button" class="link nav-return-inline" id="navInlineBack">${icon('back')}Back to p. ${origin.page}</button>` : ''}
      </div>
      <div class="nav-progress" aria-hidden="true"><i style="width:${pct}%"></i></div>
      <div class="nav-head">
        <div class="nav-tabs" role="tablist" aria-label="Book navigation">
          <button type="button" role="tab" class="nav-tab" id="navTabToc"
            aria-selected="${activeTab === 'toc'}" aria-controls="navPanelToc" tabindex="${activeTab === 'toc' ? 0 : -1}">
            Contents <small>${chapters.length}</small>
          </button>
          <button type="button" role="tab" class="nav-tab" id="navTabFind"
            aria-selected="${activeTab === 'find'}" aria-controls="navPanelFind" tabindex="${activeTab === 'find' ? 0 : -1}">
            Find in book
          </button>
        </div>
        <form class="nav-jump" id="navJumpForm" aria-label="Jump to page">
          <label for="navJumpInput">Page</label>
          <input id="navJumpInput" type="number" inputmode="numeric" min="1" max="${totalPages}" placeholder="${r.page}" aria-label="Page number between 1 and ${totalPages}">
          <button type="submit">Go</button>
        </form>
      </div>

      <div id="navPanelToc" class="nav-panel" role="tabpanel" aria-labelledby="navTabToc" ${activeTab !== 'toc' ? 'hidden' : ''}>
        <div class="nav-search-box">
          ${icon('list')}
          <input id="tocFilterInput" type="search" aria-label="Filter chapters" placeholder="Filter chapters…" autocomplete="off">
          <button type="button" class="nav-clear" id="tocFilterClear" aria-label="Clear chapter filter" hidden>${icon('x')}</button>
        </div>
        <div class="nav-status" id="tocStatus" role="status" aria-live="polite"></div>
        <div class="toc-list" id="tocList" role="list"></div>
      </div>

      <div id="navPanelFind" class="nav-panel" role="tabpanel" aria-labelledby="navTabFind" ${activeTab !== 'find' ? 'hidden' : ''}>
        <form class="nav-search-box" id="bookFindForm" role="search">
          ${icon('quill')}
          <input id="bookFindInput" type="search" aria-label="Find words or phrases in this book" placeholder="Find words or phrases in this book…" value="${esc(r._find?.query || '')}" autocomplete="off" spellcheck="false">
          <button type="button" class="nav-clear" id="bookFindClear" aria-label="Clear search" ${r._find?.query ? '' : 'hidden'}>${icon('x')}</button>
          <button type="submit" class="nav-submit">Find</button>
        </form>
        <div class="nav-status" id="bookFindStatus" role="status" aria-live="polite"></div>
        <div class="find-results" id="bookFindResults" role="list"></div>
      </div>
    </section>
  `);

  const tabToc = $('#navTabToc');
  const tabFind = $('#navTabFind');
  const panelToc = $('#navPanelToc');
  const panelFind = $('#navPanelFind');
  const tocFilter = $('#tocFilterInput');
  const tocClear = $('#tocFilterClear');
  const tocStatus = $('#tocStatus');
  const tocList = $('#tocList');
  const findForm = $('#bookFindForm');
  const findInput = $('#bookFindInput');
  const findClear = $('#bookFindClear');
  const findStatus = $('#bookFindStatus');
  const findResults = $('#bookFindResults');
  const jumpForm = $('#navJumpForm');
  const jumpInput = $('#navJumpInput');

  $('#navInlineBack')?.addEventListener('click', () => returnFromPreview(r));

  function setTab(mode, focusInput = true){
    const isFind = mode === 'find';
    tabToc.setAttribute('aria-selected', String(!isFind));
    tabToc.tabIndex = isFind ? -1 : 0;
    tabFind.setAttribute('aria-selected', String(isFind));
    tabFind.tabIndex = isFind ? 0 : -1;
    panelToc.hidden = isFind;
    panelFind.hidden = !isFind;
    if(isFind){
      if(focusInput){ findInput.focus(); findInput.select(); }
    } else {
      scrollCurrentTocItem();
      if(focusInput && !isTouch()) tocFilter.focus();
    }
  }

  tabToc.addEventListener('click', () => setTab('toc'));
  tabFind.addEventListener('click', () => setTab('find'));
  for(const t of [tabToc, tabFind]){
    t.addEventListener('keydown', e => {
      if(e.key === 'ArrowRight' || e.key === 'ArrowLeft'){
        e.preventDefault();
        const next = t === tabToc ? 'find' : 'toc';
        setTab(next, false);
        (next === 'find' ? tabFind : tabToc).focus();
      }
    });
  }

  // Jump to page
  jumpForm.addEventListener('submit', e => {
    e.preventDefault();
    const raw = Number(jumpInput.value);
    if(!Number.isFinite(raw) || raw < 1){
      jumpInput.focus();
      return;
    }
    const targetPage = Math.max(1, Math.min(totalPages, Math.round(raw)));
    const targetCh = chapterForPage(book, targetPage) || r.chapter;
    jumpToLocation(r, targetCh, targetPage);
  });

  // Searchable Table of Contents (titles & numbers only — zero spoilers)
  function renderToc(filterText = ''){
    const q = filterText.trim();
    tocClear.hidden = !q;
    const ql = q.toLowerCase();
    const matches = q
      ? chapters.filter(c => {
          const title = cleanChapterTitle(c.title).toLowerCase();
          return title.includes(ql) || String(c.title || '').toLowerCase().includes(ql) || String(c.idx) === ql;
        })
      : chapters;

    if(q){
      tocStatus.textContent = matches.length
        ? `${matches.length} of ${chapters.length} chapters match “${q}”`
        : '';
    } else {
      tocStatus.textContent = '';
    }

    if(!matches.length){
      tocList.innerHTML = `<div class="toc-empty">
        No chapter titled “${esc(q)}”.
        <div><button type="button" class="link" id="tocSearchInText">Find “${esc(q)}” in book text ${icon('arrow')}</button></div>
      </div>`;
      $('#tocSearchInText')?.addEventListener('click', () => {
        findInput.value = q;
        findClear.hidden = false;
        setTab('find', false);
        runBookSearch(q);
        findInput.focus();
      });
      return;
    }

    tocList.innerHTML = matches.map(c => {
      const isCurrent = !origin && c.id === r.chapter.id;
      const isOrigin = Boolean(origin && c.id === anchorCh.id);
      const isPreviewing = Boolean(origin && c.id === r.chapter.id && c.id !== anchorCh.id);
      const cls = isCurrent ? 'is-current' : isOrigin ? 'is-origin' : isPreviewing ? 'is-previewing' : '';
      const mins = minLabel(book, c.est_min);
      let badge = '';
      if(isCurrent) badge = `<span class="toc-badge">Current · p. ${r.page}</span>`;
      else if(isOrigin) badge = `<span class="toc-badge">Your place · p. ${origin.page}</span>`;
      else if(isPreviewing) badge = `<span class="toc-badge">Previewing · p. ${r.page}</span>`;
      else if(c.completed_at) badge = `<span class="toc-badge is-done">Finished</span>`;
      else if(c.last_read_page >= c.start_page && c.last_read_page <= c.end_page) badge = `<span>Resume p. ${c.last_read_page}</span>`;

      return `<button type="button" class="toc-item ${cls}" role="listitem" data-toc-ch="${esc(c.id)}" ${isCurrent || isOrigin ? 'aria-current="location"' : ''}>
        <span class="toc-title">${highlightFilterTitle(cleanChapterTitle(c.title), q)}</span>
        <span class="toc-meta">${pageRangeText(c.start_page, c.end_page)}</span>
        <span class="toc-sub">${badge}${badge ? ' · ' : ''}~${mins} min</span>
      </button>`;
    }).join('');

    tocList.querySelectorAll('[data-toc-ch]').forEach(btn => {
      btn.addEventListener('click', () => {
        const ch = chapters.find(c => c.id === btn.dataset.tocCh);
        if(!ch) return;
        if(origin && ch.id === origin.chapter.id){
          returnFromPreview(r);
          return;
        }
        const resume = !ch.completed_at && ch.last_read_page >= ch.start_page && ch.last_read_page <= ch.end_page
          ? ch.last_read_page
          : ch.start_page;
        jumpToLocation(r, ch, resume);
      });
    });
  }

  function scrollCurrentTocItem(){
    requestAnimationFrame(() => {
      const active = tocList.querySelector('.is-current, .is-origin');
      if(active) active.scrollIntoView({ block: 'center', behavior: 'auto' });
    });
  }

  tocFilter.addEventListener('input', () => renderToc(tocFilter.value));
  tocClear.addEventListener('click', () => { tocFilter.value = ''; renderToc(''); tocFilter.focus(); });
  tocFilter.addEventListener('keydown', e => {
    if(e.key === 'ArrowDown'){
      const first = tocList.querySelector('.toc-item');
      if(first){ e.preventDefault(); first.focus(); }
    }
  });

  // Arrow-key navigation inside TOC & Find lists
  for(const listEl of [tocList, findResults]){
    listEl.addEventListener('keydown', e => {
      if(e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      const items = [...listEl.querySelectorAll('button')];
      const i = items.indexOf(document.activeElement);
      if(i < 0) return;
      e.preventDefault();
      if(e.key === 'ArrowDown' && i + 1 < items.length) items[i + 1].focus();
      else if(e.key === 'ArrowUp'){
        if(i > 0) items[i - 1].focus();
        else (listEl === tocList ? tocFilter : findInput).focus();
      }
    });
  }

  // In-book text search (no spoilers until searched!)
  let searchSeq = 0;
  let searchTimer = null;
  let activeAbort = null;

  function renderIdleFind(){
    findStatus.textContent = '';
    findResults.innerHTML = `<div class="find-empty">
      Search exact words or phrases anywhere in this book. Opening a match previews it without moving your place.
    </div>`;
  }

  function renderFindResults(data){
    const hits = data.hits || [];
    if(!hits.length){
      findStatus.textContent = data.needs_ocr && data.source === 'unsearchable'
        ? 'This scanned edition has no searchable text yet. Open a chapter in Clean text or identify the scan first.'
        : `No exact matches for “${data.query}” in this book.`;
      findResults.innerHTML = '';
      return;
    }
    const countText = data.truncated
      ? `Showing first ${hits.length} of ${data.total} matching pages for “${data.query}”`
      : `${data.total} matching ${data.total === 1 ? 'page' : 'pages'} for “${data.query}”`;
    findStatus.textContent = countText;

    findResults.innerHTML = hits.map((hit, idx) => {
      const isActive = Boolean(r._find?.query === data.query && r.page === hit.page);
      const countBadge = hit.count > 1 ? ` · ${hit.count}×` : '';
      return `<button type="button" class="find-hit ${isActive ? 'is-active' : ''}" role="listitem" data-hit-idx="${idx}">
        <span class="find-hit-head">
          <span class="find-hit-ch">${esc(cleanChapterTitle(hit.chapter_title))}</span>
          <span class="find-hit-pg">p. ${hit.page}${countBadge}</span>
        </span>
        <span class="find-hit-snip">${renderHitParts(hit)}</span>
      </button>`;
    }).join('');

    findResults.querySelectorAll('[data-hit-idx]').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.hitIdx);
        previewSearchHit(r, hits[idx], data, idx);
      });
    });
  }

  async function runBookSearch(raw){
    const q = String(raw || '').trim();
    findClear.hidden = !q;
    clearTimeout(searchTimer);
    if(activeAbort){ activeAbort.abort(); activeAbort = null; }
    const seq = ++searchSeq;

    if(!q){
      renderIdleFind();
      return;
    }
    if(q.length < 2){
      findStatus.textContent = 'Type at least 2 characters to search.';
      findResults.innerHTML = '';
      return;
    }

    findStatus.textContent = 'Searching…';
    const ac = new AbortController();
    activeAbort = ac;
    try{
      const data = await api(`/api/books/${encodeURIComponent(book.id)}/find?q=${encodeURIComponent(q)}&limit=40`, { signal: ac.signal });
      if(seq !== searchSeq || !dialog.open || !findResults.isConnected) return;
      renderFindResults(data);
    } catch(err){
      if(err?.name === 'AbortError' || seq !== searchSeq || !findStatus.isConnected) return;
      findStatus.textContent = err.message || 'Could not search this book.';
      findResults.innerHTML = '';
    }
  }

  findInput.addEventListener('input', () => {
    const q = findInput.value;
    findClear.hidden = !q.trim();
    clearTimeout(searchTimer);
    if(!q.trim()){ runBookSearch(''); return; }
    if(q.trim().length < 2){
      findStatus.textContent = 'Type at least 2 characters to search.';
      findResults.innerHTML = '';
      return;
    }
    searchTimer = setTimeout(() => runBookSearch(q), 170);
  });
  findInput.addEventListener('keydown', e => {
    if(e.key === 'ArrowDown'){
      const first = findResults.querySelector('.find-hit');
      if(first){ e.preventDefault(); first.focus(); }
    }
  });
  findForm.addEventListener('submit', e => {
    e.preventDefault();
    runBookSearch(findInput.value);
  });
  findClear.addEventListener('click', () => {
    findInput.value = '';
    findClear.hidden = true;
    runBookSearch('');
    findInput.focus();
  });

  // Cmd/Ctrl+F while Contents dialog is already open switches straight to Find input.
  const onDialogKey = e => {
    if((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'f'){
      e.preventDefault();
      setTab('find', true);
    }
  };
  dialog.addEventListener('keydown', onDialogKey);
  dialog.addEventListener('close', () => {
    clearTimeout(searchTimer);
    if(activeAbort){ activeAbort.abort(); activeAbort = null; }
    dialog.removeEventListener('keydown', onDialogKey);
  }, { once: true });

  // Initial render of panels (strictly zero spoilers before search).
  renderToc('');
  if(r._find?.query && r._find.hits){
    renderFindResults({
      query: r._find.query,
      terms: r._find.terms,
      phrase_only: r._find.phraseOnly,
      hits: r._find.hits,
      total: r._find.total,
      truncated: r._find.truncated,
      source: r._find.source,
      needs_ocr: r._find.needsOcr,
    });
  } else {
    renderIdleFind();
  }

  if(activeTab === 'find'){
    setTimeout(() => { findInput.focus(); findInput.select(); }, 20);
  } else {
    scrollCurrentTocItem();
    if(!isTouch()) setTimeout(() => tocFilter.focus(), 20);
  }
}

// Escape returns from search preview (or clears lingering search marks) before leaving reader.
document.addEventListener('keydown', e => {
  if(e.key !== 'Escape' || dialog.open) return;
  const r = state.view === 'reader' ? state.reader : null;
  if(!r || r.focus || r.selectedBlockIdx !== null) return;
  if(r._findPreview){
    e.preventDefault();
    e.stopImmediatePropagation();
    returnFromPreview(r);
  } else if(r._find?.terms?.length){
    e.preventDefault();
    e.stopImmediatePropagation();
    clearFindMarks(r);
  }
}, true);

window.openContents = openContents;
window.wireFind = wireFind;
})();
