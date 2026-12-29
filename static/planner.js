// Browser preferences and the saved sitting stay on this device.
function localValue(key, fallback){
  try { return JSON.parse(localStorage.getItem('folio.' + key)) ?? fallback; }
  catch { return fallback; }
}

function keepLocal(key, value){
  try {
    localStorage.setItem('folio.' + key, JSON.stringify(value));
    return true;
  } catch {
    if(typeof toast === 'function') toast('Browser storage is unavailable. Changes won’t persist.');
    return false;
  }
}

const _paceModel = (() => {
  const DEFAULT_WPM = 220, MIN_WPM = 80, MAX_WPM = 500;
  const DURATIONS = [5, 10, 15, 25], DEFAULT_MIN = 10;
  const MIN_WORDS = 60, MIN_PAGE_SEC = 15, MAX_PAGE_SEC = 600;
  const MIN_SHELF_PAGES = 3, MIN_MULTI_PAGES = 6, MIN_SITTINGS = 3;
  const MAX_SHELF_PAGES = 12, MAX_TOTAL_PAGES = 48, MAX_SITTINGS = 30;

  const SHELF_NAMES = {
    cs_ml: 'CS & ML',
    math_eng: 'Math & Eng',
    languages: 'Languages',
    fiction_narrative: 'Narrative',
    philosophy_mind: 'Mind & Craft',
    academic_paper: 'Papers',
  };
  const LABEL_TO_SHELF = Object.fromEntries(
    Object.entries(SHELF_NAMES).map(([k, v]) => [v.toLowerCase(), k])
  );
  const BUCKET_PHRASES = {
    morning: 'in the morning',
    afternoon: 'in the afternoon',
    evening: 'in the evening',
    night: 'late at night',
  };

  function monoNow(){
    return typeof performance !== 'undefined' && typeof performance.now === 'function'
      ? performance.now()
      : Date.now();
  }

  function currentHour(){
    return new Date(Date.now()).getHours();
  }

  function timeBucket(hour = currentHour()){
    if(hour >= 5 && hour < 12) return 'morning';
    if(hour >= 12 && hour < 17) return 'afternoon';
    if(hour >= 17 && hour < 22) return 'evening';
    return 'night';
  }

  function clampPace(v){
    const n = Number(v);
    if(!Number.isFinite(n)) return DEFAULT_WPM;
    return Math.min(MAX_WPM, Math.max(MIN_WPM, Math.round(n / 5) * 5));
  }

  function snapMinutes(m){
    const n = Number(m);
    if(!Number.isFinite(n) || n <= 0) return DEFAULT_MIN;
    if(n <= 7.5) return 5;
    if(n <= 12.5) return 10;
    if(n <= 20) return 15;
    return 25;
  }

  function median(values){
    if(!values.length) return 0;
    const sorted = [...values].sort((a, b) => a - b);
    const mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  }

  function relSpread(values){
    if(values.length < 2) return 0;
    const sorted = [...values].sort((a, b) => a - b);
    const q1 = sorted[Math.floor((sorted.length - 1) * 0.25)];
    const q3 = sorted[Math.floor((sorted.length - 1) * 0.75)];
    const med = median(sorted) || 1;
    return (q3 - q1) / med;
  }

  function lookupBook(ref){
    if(!ref) return null;
    if(typeof ref === 'string'){
      if(SHELF_NAMES[ref]) return { shelf: ref, shelf_label: SHELF_NAMES[ref] };
      const byLabel = LABEL_TO_SHELF[ref.toLowerCase()];
      if(byLabel) return { shelf: byLabel, shelf_label: SHELF_NAMES[byLabel] };
      const found = typeof state !== 'undefined' && state.lib?.books?.find(b => b.id === ref);
      return found || { shelf: ref };
    }
    if(!ref.shelf && ref.book_id && typeof state !== 'undefined'){
      const found = state.lib?.books?.find(b => b.id === ref.book_id);
      if(found) return { ...found, ...ref, shelf: found.shelf };
    }
    return ref;
  }

  function resolveShelf(ref){
    const b = lookupBook(ref);
    if(!b) return { id: null, label: '' };
    let id = b.shelf || null;
    if(!id && b.shelf_label){
      id = LABEL_TO_SHELF[String(b.shelf_label).toLowerCase()] || null;
    }
    if(id === 'nonbook_noise') id = null;
    const label = (id && (b.shelf_label || SHELF_NAMES[id])) || b.shelf_label || '';
    return { id, label };
  }

  function isUnrescuedScan(ref){
    const b = lookupBook(ref);
    return Boolean(b?.needs_ocr && !b?.ocr_done);
  }

  function loadStore(){
    const raw = localValue('pace', null);
    const pages = Array.isArray(raw?.pages)
      ? raw.pages.filter(p => p && typeof p.w === 'number' && p.w >= MIN_WPM && p.w <= MAX_WPM)
      : [];
    const sittings = Array.isArray(raw?.sittings)
      ? raw.sittings.filter(s => s && typeof s.m === 'number' && s.m >= 1 && s.m <= 60)
      : [];
    const overrides = raw?.overrides && typeof raw.overrides === 'object' ? { ...raw.overrides } : {};
    return { pages, sittings, overrides };
  }

  function saveStore(store){
    return keepLocal('pace', {
      pages: store.pages.slice(-MAX_TOTAL_PAGES),
      sittings: store.sittings.slice(-MAX_SITTINGS),
      overrides: store.overrides || {},
    });
  }

  function findRegularShelf(items){
    if(items.length < 3) return null;
    const counts = {};
    let total = 0;
    for(const it of items){
      if(!it.s) continue;
      counts[it.s] = (counts[it.s] || 0) + 1;
      total++;
    }
    if(total < 3) return null;
    let best = null, bestCount = 0;
    for(const [s, c] of Object.entries(counts)){
      if(c > bestCount){ best = s; bestCount = c; }
    }
    return best && bestCount >= 3 && bestCount / total >= 0.6 ? best : null;
  }

  function legacyManualWpm(){
    const raw = localValue('wpm', null);
    const n = Number(raw);
    return Number.isFinite(n) && n >= MIN_WPM && n <= MAX_WPM ? clampPace(n) : null;
  }

  function resolvePace(book, ignoreOverride = false){
    const store = loadStore();
    const { id: shelf, label: shelfLabel } = resolveShelf(book);

    if(!ignoreOverride){
      if(shelf && Number.isFinite(store.overrides[shelf])){
        return { wpm: clampPace(store.overrides[shelf]), source: 'manual', shelf, shelfLabel };
      }
      if(Number.isFinite(store.overrides._global)){
        return { wpm: clampPace(store.overrides._global), source: 'manual', shelf, shelfLabel };
      }
      const legacy = legacyManualWpm();
      if(legacy !== null){
        return { wpm: legacy, source: 'manual', shelf, shelfLabel };
      }
    }

    const shelfPages = shelf ? store.pages.filter(p => p.s === shelf) : [];
    if(shelf && shelfPages.length >= MIN_SHELF_PAGES){
      return {
        wpm: clampPace(median(shelfPages.map(p => p.w))),
        source: 'shelf',
        shelf,
        shelfLabel: shelfLabel || SHELF_NAMES[shelf] || '',
        count: shelfPages.length,
      };
    }

    if(!ignoreOverride && Number.isFinite(store.overrides._last)){
      return { wpm: clampPace(store.overrides._last), source: 'manual', shelf, shelfLabel };
    }

    if(!shelf){
      const reg = findRegularShelf(store.pages.length >= 3 ? store.pages : store.sittings);
      if(reg){
        const regPages = store.pages.filter(p => p.s === reg);
        if(regPages.length >= MIN_SHELF_PAGES){
          return {
            wpm: clampPace(median(regPages.map(p => p.w))),
            source: 'regular_shelf',
            shelf: reg,
            shelfLabel: SHELF_NAMES[reg] || '',
            count: regPages.length,
          };
        }
      }
      if(store.pages.length >= MIN_SHELF_PAGES){
        return {
          wpm: clampPace(median(store.pages.map(p => p.w))),
          source: 'overall',
          shelf: null,
          shelfLabel: '',
          count: store.pages.length,
        };
      }
    } else {
      const distinctShelves = new Set(store.pages.map(p => p.s).filter(Boolean)).size;
      if(distinctShelves >= 2 && store.pages.length >= MIN_MULTI_PAGES){
        return {
          wpm: clampPace(median(store.pages.map(p => p.w))),
          source: 'overall',
          shelf,
          shelfLabel,
          count: store.pages.length,
        };
      }
    }

    return { wpm: DEFAULT_WPM, source: 'default', shelf, shelfLabel, count: shelfPages.length };
  }

  function resolveMinutes(book, ignoreOverride = false){
    const store = loadStore();
    const { id: shelf, label: shelfLabel } = resolveShelf(book);
    const bucket = timeBucket();

    if(!ignoreOverride){
      const manualShelfMin = shelf && store.overrides.minutesByShelf?.[shelf];
      if(DURATIONS.includes(manualShelfMin)){
        return { minutes: manualShelfMin, source: 'manual', shelf, shelfLabel, bucket };
      }
      if(DURATIONS.includes(store.overrides.minutes)){
        return { minutes: store.overrides.minutes, source: 'manual', shelf, shelfLabel, bucket };
      }
    }

    if(store.sittings.length < MIN_SITTINGS){
      return { minutes: DEFAULT_MIN, source: 'default', shelf, shelfLabel, bucket };
    }

    const byShelf = shelf ? store.sittings.filter(s => s.s === shelf) : [];
    const byTime = store.sittings.filter(s => s.b === bucket);
    const byShelfTime = shelf ? byShelf.filter(s => s.b === bucket) : [];

    if(byShelfTime.length >= MIN_SITTINGS){
      const mins = snapMinutes(median(byShelfTime.map(s => s.m)));
      const allShelfSame = byShelf.length >= MIN_SITTINGS && snapMinutes(median(byShelf.map(s => s.m))) === mins;
      const otherTimeDiff = store.sittings.some(s => s.b !== bucket) &&
        snapMinutes(median(store.sittings.map(s => s.m))) !== mins;
      return {
        minutes: mins,
        source: otherTimeDiff && !allShelfSame ? 'shelf_time' : 'shelf',
        shelf,
        shelfLabel: shelfLabel || SHELF_NAMES[shelf] || '',
        bucket,
      };
    }

    if(byShelf.length >= MIN_SITTINGS && byTime.length >= MIN_SITTINGS){
      const shelfValues = byShelf.map(s => s.m);
      const timeValues = byTime.map(s => s.m);
      if(relSpread(timeValues) < relSpread(shelfValues)){
        return { minutes: snapMinutes(median(timeValues)), source: 'time', shelf, shelfLabel, bucket };
      }
      return {
        minutes: snapMinutes(median(shelfValues)),
        source: 'shelf',
        shelf,
        shelfLabel: shelfLabel || SHELF_NAMES[shelf] || '',
        bucket,
      };
    }

    if(byShelf.length >= MIN_SITTINGS){
      return {
        minutes: snapMinutes(median(byShelf.map(s => s.m))),
        source: 'shelf',
        shelf,
        shelfLabel: shelfLabel || SHELF_NAMES[shelf] || '',
        bucket,
      };
    }

    if(byTime.length >= MIN_SITTINGS){
      const timeMins = snapMinutes(median(byTime.map(s => s.m)));
      const hasOtherBuckets = store.sittings.some(s => s.b !== bucket);
      const reg = !shelf ? findRegularShelf(store.sittings) : null;
      if(!hasOtherBuckets && reg){
        const regSittings = store.sittings.filter(s => s.s === reg);
        if(regSittings.length >= MIN_SITTINGS){
          return {
            minutes: snapMinutes(median(regSittings.map(s => s.m))),
            source: 'regular_shelf',
            shelf: reg,
            shelfLabel: SHELF_NAMES[reg] || '',
            bucket,
          };
        }
      }
      return {
        minutes: timeMins,
        source: hasOtherBuckets ? 'time' : 'completed',
        shelf,
        shelfLabel,
        bucket,
      };
    }

    if(!shelf){
      const reg = findRegularShelf(store.sittings);
      if(reg){
        const regSittings = store.sittings.filter(s => s.s === reg);
        if(regSittings.length >= MIN_SITTINGS){
          return {
            minutes: snapMinutes(median(regSittings.map(s => s.m))),
            source: 'regular_shelf',
            shelf: reg,
            shelfLabel: SHELF_NAMES[reg] || '',
            bucket,
          };
        }
      }
    }

    return {
      minutes: snapMinutes(median(store.sittings.map(s => s.m))),
      source: 'completed',
      shelf,
      shelfLabel,
      bucket,
    };
  }

  function buildReason(book){
    const pace = resolvePace(book);
    const dur = resolveMinutes(book);
    const manualPace = pace.source === 'manual';
    const manualDur = dur.source === 'manual';
    const adaptedPace = !manualPace && pace.source !== 'default' && pace.wpm !== DEFAULT_WPM;
    const adaptedDur = !manualDur && dur.source !== 'default' && dur.minutes !== DEFAULT_MIN;

    if(!manualPace && !manualDur && !adaptedPace && !adaptedDur) return '';

    if(manualPace && manualDur) return `Set manually · ${pace.wpm} wpm, ${dur.minutes} min`;
    if(manualPace && !adaptedDur) return `Set manually · ${pace.wpm} wpm`;
    if(manualDur && !adaptedPace) return `Set manually · ${dur.minutes} min`;

    const parts = [];
    if(manualPace){
      parts.push(`Set manually · ${pace.wpm} wpm`);
    } else if(adaptedPace){
      if(pace.source === 'shelf' && pace.shelfLabel){
        parts.push(`${pace.wpm} wpm from your ${pace.shelfLabel} pages`);
      } else if(pace.source === 'regular_shelf' && pace.shelfLabel){
        parts.push(`${pace.wpm} wpm from your regular ${pace.shelfLabel} reading`);
      } else {
        parts.push(`${pace.wpm} wpm across your shelves`);
      }
    }

    if(manualDur){
      parts.push(`${dur.minutes} min set manually`);
    } else if(adaptedDur){
      const when = BUCKET_PHRASES[dur.bucket] || 'at this hour';
      if(dur.source === 'shelf_time' && dur.shelfLabel){
        parts.push(`${dur.minutes} min on ${dur.shelfLabel} ${when}`);
      } else if(dur.source === 'time'){
        parts.push(adaptedPace ? `${dur.minutes} min ${when}` : `${dur.minutes} min fits your usual reads ${when}`);
      } else if(dur.source === 'shelf' && dur.shelfLabel){
        if(adaptedPace && pace.shelf === dur.shelf){
          parts.push(`${dur.minutes} min usual sitting`);
        } else {
          parts.push(`${dur.minutes} min fits your usual ${dur.shelfLabel} reads`);
        }
      } else if(dur.source === 'regular_shelf' && dur.shelfLabel){
        parts.push(`${dur.minutes} min from your regular ${dur.shelfLabel} reads`);
      } else {
        parts.push(adaptedPace ? `${dur.minutes} min sittings you finish` : `${dur.minutes} min matches the sittings you usually finish`);
      }
    }

    return parts.join(' · ');
  }

  function isReaderDistracted(r){
    if(!r || r.review || r.source) return true;
    if(typeof document !== 'undefined' && document.hidden) return true;
    if(typeof dialog !== 'undefined' && dialog?.open) return true;
    if(r.unfolding || r.unfolded || (r.selectedBlockIdx !== null && r.selectedBlockIdx !== undefined)) return true;
    if(r.translatingKey) return true;
    if(typeof state !== 'undefined' && (state.recapSpeaking || state.recapAudio || state.recording)) return true;
    return false;
  }

  function ensureReaderPace(r, sitting = null, reset = false){
    if(!r) return null;
    if(reset || !r._pace){
      const now = monoNow();
      const alreadyDone = Boolean(r.chapter?.completed_at);
      const ignore = Boolean(r.review || r.source || alreadyDone);
      r._pace = {
        startedHour: currentHour(),
        bucket: timeBucket(),
        wasCompleted: alreadyDone,
        initialLastRead: alreadyDone ? 0 : Number(r.chapter?.last_read_page || 0),
        ignoreSitting: ignore,
        plannedMinutes: Number(sitting?.minutes || sitting?.est_min) || null,
        plannedEndPage: Number(sitting?.end_page || r.stopPage || r.chapter?.end_page) || null,
        currentPage: r.page,
        lastPage: r.page,
        visitedPages: new Set(),
        pageInterrupted: false,
        activeMs: 0,
        segStart: (!ignore && !isReaderDistracted(r)) ? now : 0,
        pdfSample: (!ignore && !isReaderDistracted(r) && !(r.chapter?.last_read_page && r.page < r.chapter.last_read_page))
          ? { page: r.page, started: now }
          : null,
        forwardPages: 0,
        cleanPagesCounted: 0,
        navSeq: 0,
        pendingObs: null,
        ended: false,
      };
    }
    return r._pace;
  }

  function flushActiveSegment(ps, now = monoNow()){
    if(!ps || !ps.segStart) return;
    const elapsed = now - ps.segStart;
    ps.segStart = 0;
    if(elapsed > 0 && elapsed <= MAX_PAGE_SEC * 1000){
      ps.activeMs += elapsed;
    }
  }

  function resumeActiveSegment(r, ps, now = monoNow()){
    if(!ps || ps.ended || ps.ignoreSitting) return;
    if(!ps.segStart && !isReaderDistracted(r)){
      ps.segStart = now;
    }
  }

  function rollbackPendingObs(ps){
    const obs = ps?.pendingObs;
    if(!obs) return;
    ps.pendingObs = null;
    const store = loadStore();
    const idx = store.pages.findLastIndex(p => p.s === obs.shelf && p.w === obs.wpm);
    if(idx >= 0){
      store.pages.splice(idx, 1);
      saveStore(store);
    }
    const speeds = localValue('speeds', []);
    if(speeds.length && speeds[speeds.length - 1] === obs.wpm){
      keepLocal('speeds', speeds.slice(0, -1));
    }
    if(ps.cleanPagesCounted > 0) ps.cleanPagesCounted--;
  }

  function recordPageSpeed(shelf, rawSpeed){
    const wpm = Math.round(rawSpeed);
    const store = loadStore();
    const kept = [];
    let shelfCount = 0;
    for(let i = store.pages.length - 1; i >= 0; i--){
      const p = store.pages[i];
      if(p.s === shelf){
        if(shelfCount >= MAX_SHELF_PAGES - 1) continue;
        shelfCount++;
      }
      kept.push(p);
    }
    kept.reverse();
    kept.push({ s: shelf, w: wpm, h: currentHour() });
    store.pages = kept;
    saveStore(store);

    const speeds = localValue('speeds', []);
    keepLocal('speeds', [...speeds.slice(-4), wpm]);
    return { shelf, wpm };
  }

  function preliminaryPace(book){
    const store = loadStore();
    const { id: shelf } = resolveShelf(book);
    const shelfPages = shelf ? store.pages.filter(p => p.s === shelf).map(p => p.w) : [];
    if(shelfPages.length >= 2) return clampPace(median(shelfPages));
    const legacy = localValue('speeds', []).filter(n => typeof n === 'number' && n >= MIN_WPM && n <= MAX_WPM);
    if(legacy.length >= 2) return clampPace(median(legacy));
    return null;
  }

  function setManualPace(wpm, book = null){
    const store = loadStore();
    const val = clampPace(wpm);
    const { id: shelf } = resolveShelf(book);
    if(shelf){
      store.overrides[shelf] = val;
      store.overrides._last = val;
      delete store.overrides._global;
    } else {
      store.overrides._global = val;
      store.overrides._last = val;
    }
    try { localStorage.removeItem('folio.wpm'); } catch {}
    saveStore(store);
  }

  function clearManualOverride(book = null){
    const store = loadStore();
    const { id: shelf } = resolveShelf(book);
    if(shelf){
      delete store.overrides[shelf];
      if(store.overrides.minutesByShelf) delete store.overrides.minutesByShelf[shelf];
    }
    delete store.overrides._global;
    delete store.overrides._last;
    delete store.overrides.minutes;
    try { localStorage.removeItem('folio.wpm'); } catch {}
    saveStore(store);
  }

  function resetAllHistory(){
    try {
      localStorage.removeItem('folio.pace');
      localStorage.removeItem('folio.wpm');
      localStorage.removeItem('folio.speeds');
    } catch {}
  }

  function hasAnyHistory(){
    const store = loadStore();
    const legacy = localValue('speeds', []);
    return store.pages.length > 0 || store.sittings.length > 0 || legacy.length > 0;
  }

  function hasManualOverride(book){
    return resolvePace(book, false).source === 'manual' || resolveMinutes(book, false).source === 'manual';
  }

  return {
    DEFAULT_WPM,
    DURATIONS,
    DEFAULT_MIN,
    MIN_WORDS,
    MIN_PAGE_SEC,
    MAX_PAGE_SEC,
    MIN_WPM,
    MAX_WPM,
    monoNow,
    clampPace,
    resolveShelf,
    isUnrescuedScan,
    loadStore,
    saveStore,
    resolvePace,
    resolveMinutes,
    buildReason,
    isReaderDistracted,
    ensureReaderPace,
    flushActiveSegment,
    resumeActiveSegment,
    rollbackPendingObs,
    recordPageSpeed,
    preliminaryPace,
    setManualPace,
    clearManualOverride,
    resetAllHistory,
    hasAnyHistory,
    hasManualOverride,
  };
})();

function readingPace(book){
  return _paceModel.resolvePace(book).wpm;
}

function suggestedMinutes(book){
  return _paceModel.resolveMinutes(book).minutes;
}

function paceReason(book){
  return _paceModel.buildReason(book);
}

function resetPace(book = null, clearHistory = false){
  if(clearHistory || !_paceModel.hasManualOverride(book)){
    _paceModel.resetAllHistory();
  } else {
    _paceModel.clearManualOverride(book);
  }
}

// Shelf estimates are sampled at 220 wpm. The planner counts the actual pages.
function pacedMinutes(book, minutes){
  return Math.ceil(book?.needs_ocr ? minutes : minutes * 220 / readingPace(book));
}

function startSitting(r, sitting = null){
  if(!r) return;
  r.sample = null;
  _paceModel.ensureReaderPace(r, sitting, true);
}

function interruptPace(r){
  const target = r || (typeof state !== 'undefined' ? state.reader : null);
  if(!target) return;
  target.sample = null;
  const ps = target._pace;
  if(ps){
    _paceModel.flushActiveSegment(ps);
    ps.pdfSample = null;
    ps.pageInterrupted = true;
  }
}

function measurePage(r, lines){
  if(!r) return;
  const ps = _paceModel.ensureReaderPace(r);
  const now = _paceModel.monoNow();

  if(ps.currentPage !== r.page){
    ps.navSeq++;
    const prev = ps.currentPage;
    if(ps.pendingObs){
      if(r.page === ps.pendingObs.page + 1) ps.pendingObs = null;
      else _paceModel.rollbackPendingObs(ps);
    }
    if(prev !== undefined && prev !== null) ps.visitedPages.add(prev);
    const sequential = prev === undefined || prev === null || r.page === prev + 1;
    ps.lastPage = prev;
    ps.currentPage = r.page;
    ps.pageInterrupted = !sequential;
    r.sample = null;
    ps.pdfSample = null;
    if(sequential) ps.forwardPages++;
  }

  if(ps.wasCompleted || _paceModel.isReaderDistracted(r) || ps.pageInterrupted){
    r.sample = null;
    ps.pdfSample = null;
    return;
  }
  if((ps.initialLastRead && r.page < ps.initialLastRead) || ps.visitedPages.has(r.page)){
    r.sample = null;
    ps.pdfSample = null;
    return;
  }

  _paceModel.resumeActiveSegment(r, ps, now);

  const tokens = (lines || []).join(' ').trim().split(/\s+/).filter(Boolean);
  const words = tokens.length;
  if(words < _paceModel.MIN_WORDS){
    r.sample = null;
    ps.pdfSample = null;
    return;
  }
  if(r.sample && r.sample.page === r.page){
    r.sample.words = words;
    return;
  }
  ps.pdfSample = null;
  r.sample = { page: r.page, words, started: now };
}

function countPage(r){
  if(!r) return;
  const ps = _paceModel.ensureReaderPace(r);
  const now = _paceModel.monoNow();
  let sample = r.sample;
  r.sample = null;

  if(!sample && !r.clean && ps.pdfSample && ps.pdfSample.page === r.page){
    const blocks = r.pageBlocks?.[r.page]?.blocks;
    if(Array.isArray(blocks) && blocks.length){
      const words = blocks.map(b => b.text || '').join(' ').trim().split(/\s+/).filter(Boolean).length;
      if(words >= _paceModel.MIN_WORDS){
        sample = { page: r.page, words, started: ps.pdfSample.started };
      }
    }
  }
  ps.pdfSample = null;

  const distracted = _paceModel.isReaderDistracted(r) || ps.wasCompleted || ps.pageInterrupted;
  if(!distracted){
    _paceModel.flushActiveSegment(ps, now);
    _paceModel.resumeActiveSegment(r, ps, now);
  } else {
    ps.segStart = 0;
  }

  const countedPage = sample?.page ?? r.page;
  const alreadySeen = ps.visitedPages.has(countedPage) || (ps.initialLastRead && countedPage < ps.initialLastRead);
  if(countedPage !== undefined && countedPage !== null){
    ps.visitedPages.add(countedPage);
  }

  let recorded = null;
  if(sample && !distracted && !alreadySeen && sample.page === r.page){
    const seconds = (now - sample.started) / 1000;
    const speed = sample.words * 60 / seconds;
    if(seconds >= _paceModel.MIN_PAGE_SEC && seconds <= _paceModel.MAX_PAGE_SEC &&
       speed >= _paceModel.MIN_WPM && speed <= _paceModel.MAX_WPM){
      const { id: shelf } = _paceModel.resolveShelf(r.book);
      const obs = _paceModel.recordPageSpeed(shelf || 'general', speed);
      ps.cleanPagesCounted++;
      recorded = { shelf: obs.shelf, wpm: obs.wpm, page: sample.page };
    }
  }

  const seq = ++ps.navSeq;
  ps.pendingObs = recorded;

  if(typeof queueMicrotask === 'function'){
    queueMicrotask(() => {
      if(ps.navSeq !== seq) return;
      if(r.page === countedPage + 1){
        ps.pendingObs = null;
        ps.lastPage = countedPage;
        ps.currentPage = r.page;
        ps.pageInterrupted = false;
        ps.forwardPages++;
        const afterTurn = _paceModel.monoNow();
        _paceModel.resumeActiveSegment(r, ps, afterTurn);
        if(!r.clean && !_paceModel.isReaderDistracted(r) && !ps.visitedPages.has(r.page) &&
           !(ps.initialLastRead && r.page < ps.initialLastRead)){
          ps.pdfSample = { page: r.page, started: afterTurn };
        }
      } else if(r.page === countedPage){
        ps.pendingObs = null;
      } else {
        _paceModel.rollbackPendingObs(ps);
        ps.currentPage = r.page;
        ps.pageInterrupted = true;
        r.sample = null;
        ps.pdfSample = null;
      }
    });
  }
}

function endSitting(r, completedBool = false){
  if(!r) return;
  const ps = r._pace;
  if(!ps || ps.ended) return;
  const now = _paceModel.monoNow();

  if(completedBool && (r.sample || ps.pdfSample) && !ps.pageInterrupted && !_paceModel.isReaderDistracted(r)){
    countPage(r);
  } else {
    r.sample = null;
    ps.pdfSample = null;
    if(!_paceModel.isReaderDistracted(r)) _paceModel.flushActiveSegment(ps, now);
    else ps.segStart = 0;
  }

  ps.ended = true;
  ps.navSeq++;
  ps.pendingObs = null;

  if(ps.ignoreSitting || ps.wasCompleted) return;

  const activeSec = ps.activeMs / 1000;
  const pagesMoved = ps.forwardPages + ps.cleanPagesCounted;
  if(completedBool){
    if(activeSec < 45) return;
  } else {
    if(activeSec < 90 || pagesMoved < 1) return;
  }

  const minutes = Math.min(60, Math.max(1, Math.round(activeSec / 6) / 10));
  const { id: shelf } = _paceModel.resolveShelf(r.book);
  const store = _paceModel.loadStore();
  store.sittings.push({
    s: shelf || null,
    m: minutes,
    p: ps.plannedMinutes,
    c: completedBool ? 1 : 0,
    b: ps.bucket,
  });
  _paceModel.saveStore(store);
}

if(typeof document !== 'undefined' && typeof document.addEventListener === 'function'){
  document.addEventListener('visibilitychange', () => {
    const r = typeof state !== 'undefined' ? state.reader : null;
    if(!r) return;
    if(document.hidden){
      interruptPace(r);
    } else if(r._pace && !r._pace.ended){
      _paceModel.resumeActiveSegment(r, r._pace);
    }
  });
}

if(typeof dialog !== 'undefined' && typeof dialog?.addEventListener === 'function'){
  dialog.addEventListener('close', () => {
    const r = typeof state !== 'undefined' && state.view === 'reader' ? state.reader : null;
    if(r?._pace && !r._pace.ended){
      _paceModel.resumeActiveSegment(r, r._pace);
    }
  });
}

function savedSitting(){
  const plan = localValue('plan', null);
  const book = state.lib.books.find(b => b.id === plan?.bookId);
  if(!book?.next_chapter_id) return '';
  return `<section class="wrap saved-sitting">
    <img src="${book.cover_url}" alt="">
    <div><span class="tag">Saved for later · ${Number(plan.minutes)} min</span><h3>${esc(book.title)}</h3></div>
    <button class="link" id="startSaved">Start reading ${icon('arrow')}</button>
    <button class="link" id="editSaved">Edit</button>
    <button class="link" id="calendar">Calendar file ${icon('down')}</button>
    <button class="icon" id="forgetPlan" aria-label="Remove saved sitting">${icon('x')}</button>
  </section>`;
}

function wireSitting(){
  if(!$('#startSaved')) return;
  const plan = localValue('plan', null);
  const book = state.lib.books.find(b => b.id === plan.bookId);
  $('#forgetPlan').onclick = () => { keepLocal('plan', null); render(); };
  $('#editSaved').onclick = () => openPlanner(book, plan.minutes);
  $('#calendar').onclick = () => calendarDialog(plan.minutes, plan.sittings);
  $('#startSaved').onclick = async e => {
    const button = e.currentTarget;
    button.disabled = true;
    try {
      const current = await api(`/api/books/${book.id}`);
      if(!current.next_chapter_id){ state.lib = await api("/api/library"); render(); return; }
      const {pick} = await fitSitting(current, plan.minutes, readingPace(current));
      if(!button.isConnected) return;
      if(!pick) return openPlanner(current, plan.minutes);
      pick.minutes = plan.minutes;
      await openChapter(current.id, pick.id, pick.start_page, false, pick);
    } catch(err){ toast(err.message); }
    finally { button.disabled = false; }
  };
}

function fitSitting(book, minutes, wpm = readingPace(book)){
  const safeWpm = _paceModel.clampPace(wpm);
  return api(`/api/chapters/${book.next_chapter_id}/session?minutes=${minutes}&wpm=${safeWpm}`);
}

function openPlanner(book, minutes = suggestedMinutes(book)){
  const autoPaceInfo = _paceModel.resolvePace(book, true);
  const autoPace = autoPaceInfo.wpm;
  const autoMin = _paceModel.resolveMinutes(book, true).minutes;
  const initialPace = readingPace(book);
  const previous = localValue('plan', null);
  let manualTouched = _paceModel.hasManualOverride(book);

  showDialog('Plan a read', `<section class="planner">
    <div class="plan-book"><img alt="" src="${book.cover_url}"><div>
      <small>${esc(book.title)}</small><h3 id="planChapter">Next unfinished chapter</h3>
    </div></div>
    <div class="durations" aria-label="Time available" role="group">
      ${[5,10,15,25].map(n=>`<button data-minutes="${n}" aria-pressed="${minutes===n}">${n} min</button>`).join('')}
    </div>
    <label for="pace">Reading pace <output id="paceLabel"></output></label>
    <input id="pace" type="range" min="80" max="500" step="5" value="${initialPace}">
    <div id="paceNote"></div>
    <div class="estimate" role="status"><strong id="estimate"></strong>
      <div class="chapter-line"><i></i></div><small id="planDetail"></small>
      <p id="finishDate"></p>
    </div>
    <div class="actions">
      <button class="primary" id="startPlan" disabled>Read now ${icon('arrow')}</button>
      <button class="link" id="savePlan" disabled>${previous ? 'Replace saved plan' : 'Save for later'}</button>
    </div>
  </section>`);
  dress(book, dialog);
  const slider = $('#pace'), save = $('#savePlan'), start = $('#startPlan'), note = $('#paceNote');
  let generation = 0, pick, timer, sittings;

  function renderPaceNote(){
    const curVal = Number(slider.value);
    const prelim = _paceModel.preliminaryPace(book);
    const hasMeasuredPace = autoPaceInfo.source !== 'default';
    const reason = curVal !== autoPace
      ? `Set manually · ${curVal} wpm`
      : paceReason(book);

    if(curVal !== autoPace || _paceModel.hasManualOverride(book)){
      const resetLbl = hasMeasuredPace
        ? `Use measured pace · ${autoPace} wpm`
        : 'Reset to 220 wpm';
      note.innerHTML = `<small id="paceReason">${esc(reason || `Set manually · ${curVal} wpm`)}</small>` +
        `<button type="button" class="link" id="resetPace">${esc(resetLbl)}</button>`;
    } else if(reason){
      note.innerHTML = `<small id="paceReason">${esc(reason)}</small>` +
        `<button type="button" class="link" id="resetPace">Reset learned pace</button>`;
    } else if(prelim !== null && prelim !== curVal){
      note.innerHTML = `<button type="button" class="link" id="usePace">Use my recent pace · ${prelim} wpm</button>`;
    } else if(_paceModel.hasAnyHistory()){
      note.innerHTML = `<small id="paceReason">Adapts per shelf from uninterrupted reading.</small>` +
        `<button type="button" class="link" id="resetPace">Reset learned pace</button>`;
    } else {
      note.innerHTML = `<small id="paceReason">Folio adapts pace and sitting length after a few uninterrupted pages.</small>`;
    }

    if($('#usePace')){
      $('#usePace').onclick = () => {
        slider.value = prelim;
        manualTouched = Number(slider.value) !== autoPace;
        renderPaceNote();
        refresh();
      };
    }
    if($('#resetPace')){
      $('#resetPace').onclick = () => {
        if(Number(slider.value) !== autoPace || _paceModel.hasManualOverride(book)){
          _paceModel.clearManualOverride(book);
          manualTouched = false;
          slider.value = autoPace;
          minutes = autoMin;
        } else {
          _paceModel.resetAllHistory();
          manualTouched = false;
          slider.value = _paceModel.DEFAULT_WPM;
          minutes = _paceModel.DEFAULT_MIN;
        }
        choices.forEach(b => b.setAttribute('aria-pressed', Number(b.dataset.minutes) === minutes));
        renderPaceNote();
        refresh();
      };
    }
  }

  function persistPaceChoice(){
    const chosen = Number(slider.value);
    if(manualTouched && chosen !== autoPace){
      _paceModel.setManualPace(chosen, book);
    } else if(!manualTouched && _paceModel.hasManualOverride(book) && chosen === autoPace){
      _paceModel.clearManualOverride(book);
    }
  }

  function refresh(delay = 0){
    const current = ++generation;
    clearTimeout(timer);
    save.disabled = start.disabled = true;
    $('#paceLabel').textContent = slider.value + ' words/min';
    $('#estimate').textContent = 'Fitting pages…';
    $('.chapter-line').hidden = true;
    $('#planDetail').textContent = '';
    $('#finishDate').textContent = '';
    sittings = null;
    timer = setTimeout(async () => {
      if(!slider.isConnected || !dialog.open) return;
      try {
        const result = await fitSitting(book, minutes, slider.value);
        if(current !== generation || !slider.isConnected) return;
        pick = result.pick;
        if(!pick){ $('#estimate').textContent = result.reason; return; }
        $('#planChapter').textContent = cleanChapterTitle(pick.title);
        const {chapter_start_page:a, chapter_end_page:b, start_page:first, end_page:last} = pick;
        const range = first === last ? 'Page ' + first : `Pages ${first}–${last}`;
        $('#estimate').textContent = `${range} · ~${pick.est_min} min`;
        $('.chapter-line').hidden = false;
        $('.chapter-line').style.setProperty('--n', b-a+1);
        $('.chapter-line i').style.marginLeft = 100*(first-a)/(b-a+1) + '%';
        $('.chapter-line i').style.width = 100*(last-first+1)/(b-a+1) + '%';
        $('#planDetail').textContent = last === b ? 'To the end of the chapter' : `Next time, pick up on page ${last + 1}`;
        if(result.remaining?.sittings){
          const {sittings:count, longest_page_min:longest} = result.remaining;
          const lastDay = new Date(Date.now());
          lastDay.setDate(lastDay.getDate() + count);
          const when = lastDay.toLocaleDateString('en-GB',{day:'numeric', month:'long',year:lastDay.getFullYear() === new Date(Date.now()).getFullYear() ? undefined : 'numeric'});
          $('#finishDate').textContent = count === 1 ? 'One sitting left to finish the book.' :
            longest > minutes ? 'About ' + count + ' sittings. Some pages need up to ' + longest + ' minutes.' :
            'About ' + count + ' sittings left. Read once a day from tomorrow to finish by ' + when + '.';
          if(longest <= minutes) sittings = count;
        }
        save.disabled = start.disabled = false;
      } catch(err){
        if(slider.isConnected && current === generation) $('#estimate').textContent = err.message;
      }
    }, delay);
  }

  const choices = dialog.querySelectorAll('[data-minutes]');
  choices.forEach(btn => btn.onclick = () => {
    minutes = Number(btn.dataset.minutes);
    choices.forEach(b => b.setAttribute('aria-pressed', b === btn));
    refresh();
  });
  slider.oninput = () => {
    manualTouched = Number(slider.value) !== autoPace;
    renderPaceNote();
    refresh(100);
  };
  save.onclick = () => {
    if(!keepLocal('plan', {bookId:book.id, minutes, sittings})) return;
    persistPaceChoice();
    dialog.close();
    goHome();
  };
  start.onclick = () => {
    persistPaceChoice();
    dialog.close();
    pick.minutes = minutes;
    openChapter(book.id, pick.id, pick.start_page, false, pick);
  };
  renderPaceNote();
  refresh();
}

function calendarDialog(minutes, sittings){
  showDialog('Make time tomorrow', `<p>Download a ${minutes}-minute calendar event. The event is called “Read with Folio” and omits the book title.</p>
    <form id="calendarForm" class="dialog-foot">
    ${sittings > 1 ? `<label class="repeat-plan"><input type="checkbox" id="dailyRead"> Repeat daily for ${Number(sittings)} days</label>` : ''}
    <label>Local time <input type="time" value="08:00" required></label>
    <button class="primary">Download .ics ${icon('down')}</button></form>`);
  $('#calendarForm').onsubmit = e => {
    e.preventDefault();
    const [h,m] = $('#calendarForm input[type=time]').value.split(':').map(Number);
    const start = new Date(Date.now());
    start.setDate(start.getDate() + 1);
    start.setHours(h,m,0,0);
    const stamp = d => d.toISOString().replace(/[-:]/g,'').replace(/\.\d+Z$/,'Z');
    const lines = ['BEGIN:VCALENDAR','VERSION:2.0','PRODID:-//Folio//Reading//EN','BEGIN:VEVENT',
      'UID:' + start.getTime() + '@folio.local', 'DTSTAMP:' + stamp(new Date(Date.now())), 'SUMMARY:Read with Folio',
      'DTSTART:' + stamp(start),'DTEND:' + stamp(new Date(+start + minutes*60000)),
      ...($('#dailyRead')?.checked ? ['RRULE:FREQ=DAILY;COUNT=' + Number(sittings)] : []),
      'URL:' + location.origin + '/', 'END:VEVENT','END:VCALENDAR',''];
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([lines.join('\r\n')], {type:'text/calendar'}));
    link.download = 'folio.ics';
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href), 1000);
    dialog.close();
  };
}

// The hero already gives the time and page range. Explain what the sitting covers.
function sittingReason(pick){
  if(pick.matched_phrase) return 'You’ll find “' + pick.matched_phrase + '” on page ' + pick.matched_page + '.';
  const partial = pick.end_page < pick.chapter_end_page;
  if(partial) return 'Pause after page ' + pick.end_page + '. Folio will keep your place.';
  if(pick.start_page > pick.chapter_start_page) return 'Finish the chapter you started.';
  if(pick.completed_at) return 'Revisit a chapter you finished.';
  if(!state?.rec?.max_minutes) return pick.idx === 1 ? 'Start at the beginning.' : 'Chapter ' + pick.idx + ' of this book.';
  return pick.idx === 1 ? 'The whole first chapter fits.' : 'You have time for the whole chapter.';
}
