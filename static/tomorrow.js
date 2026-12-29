// Tomorrow's Bookmark — carry one spoiler-free unresolved question into the next sitting.
// Loaded in <head> alongside planner.js and reading.js; never accesses DOM/state at module eval time.

let _tmEndSeq = 0;
let _tmEndAbort = null;
const _tmBookOpSeq = Object.create(null);
const _tmSampleRestoring = Object.create(null);

function _tmIsPublic(){
  return typeof state !== 'undefined' && Boolean(state.publicMode || state.lib?.public_mode);
}

function _tmIsPublicSample(book){
  return Boolean(book && book.sample && _tmIsPublic());
}

function _tmValidChapterId(id){
  return typeof id === 'string' && /^[a-z0-9]+_c[0-9]+$/.test(id);
}

function _tmReadSampleStore(){
  if(typeof localValue !== 'function') return {};
  const raw = localValue('sampleTomorrow', {});
  return raw && typeof raw === 'object' ? raw : {};
}

function _tmRememberSample(book, tomorrowObj){
  if(!_tmIsPublicSample(book) || typeof keepLocal !== 'function') return;
  const store = _tmReadSampleStore();
  if(!tomorrowObj){
    delete store[book.id];
  } else {
    store[book.id] = {
      book_id: book.id,
      chapter_id: tomorrowObj.chapter_id,
      chapter_title: tomorrowObj.chapter_title || '',
      start_page: tomorrowObj.start_page,
      end_page: tomorrowObj.end_page,
      source_page: tomorrowObj.source_page,
      block_idx: tomorrowObj.block_idx ?? null,
      quote: tomorrowObj.quote || '',
      question: tomorrowObj.question,
      answer: tomorrowObj.answer || '',
      origin: tomorrowObj.origin || 'user',
      language_code: tomorrowObj.language_code || 'en-IN',
      answered_at: tomorrowObj.answered_at || null,
      resume_chapter_id: tomorrowObj.resume_chapter_id || null,
      resume_chapter_title: tomorrowObj.resume_chapter_title || null,
      resume_page: tomorrowObj.resume_page || null,
    };
  }
  keepLocal('sampleTomorrow', store);
}

function _tmGetBook(bookId, fallback){
  return state.lib?.books?.find(b => b.id === bookId) || fallback || null;
}

function _tmSetBookTomorrow(bookId, value){
  const b = state.lib?.books?.find(x => x.id === bookId);
  if(b) b.tomorrow = value || null;
  if(b && _tmIsPublicSample(b)) _tmRememberSample(b, value || null);
}

function _tmEffective(book){
  if(!book || !book.next_chapter_id) return null;
  if(book.tomorrow) return book.tomorrow;
  if(_tmIsPublicSample(book)){
    const cached = _tmReadSampleStore()[book.id];
    if(cached && cached.question && _tmValidChapterId(cached.chapter_id) && cached.chapter_id.startsWith(book.id + '_')){
      return cached;
    }
  }
  return null;
}

function _tmPageLabel(startPage, endPage){
  if(!startPage && !endPage) return '';
  if(!endPage || startPage === endPage) return 'p. ' + (startPage || endPage);
  return 'pp. ' + startPage + '–' + endPage;
}

function _tmResolveResume(book, tm){
  const pick = state.lib?.featured?.pick;
  const chId = book.next_chapter_id || tm.resume_chapter_id || tm.chapter_id;
  let page = null;
  if(pick && pick.book_id === book.id && pick.id === chId){
    page = Number(pick.last_read_page || pick.start_page || 0) || null;
  }
  if(!page && tm.resume_chapter_id === chId && tm.resume_page){
    page = Number(tm.resume_page);
  }
  if(chId === tm.chapter_id && tm.end_page && (!page || page <= tm.end_page)){
    const chEnd = (pick && pick.id === chId && pick.end_page) ? Number(pick.end_page) : null;
    if(!chEnd || tm.end_page < chEnd) page = Number(tm.end_page) + 1;
  }
  return { chapterId: chId, page };
}

function _tmQueueForHomeSync(promise){
  // Ensure goHome()'s `progressSave.then(() => api('/api/library'))` reads after our write commits.
  if(typeof progressSave !== 'undefined' && progressSave && typeof progressSave.then === 'function'){
    progressSave = progressSave.then(() => promise.catch(() => null));
  }
}

function _tmSyncShelfQuietly(){
  if(typeof state !== 'undefined' && state.view === 'shelf' && !state.query && typeof dialog !== 'undefined' && !dialog.open){
    render();
  }
}

async function _tmSaveToServer(book, payload, queueForHome = false){
  const op = (_tmBookOpSeq[book.id] = (_tmBookOpSeq[book.id] || 0) + 1);
  const req = api('/api/books/' + encodeURIComponent(book.id) + '/tomorrow', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if(queueForHome) _tmQueueForHomeSync(req);
  const res = await req;
  if(op === _tmBookOpSeq[book.id]){
    _tmSetBookTomorrow(book.id, res.tomorrow);
  }
  return res.tomorrow;
}

async function _tmSaveAnswerToServer(book, tm, answerText){
  const pendingRestore = _tmSampleRestoring[book.id];
  if(pendingRestore){
    await pendingRestore.catch(() => null);
  }
  const op = (_tmBookOpSeq[book.id] = (_tmBookOpSeq[book.id] || 0) + 1);
  const url = '/api/books/' + encodeURIComponent(book.id) + '/tomorrow/answer';
  let res;
  try{
    res = await api(url, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ answer: answerText }),
    });
  } catch(err){
    // If a public demo server cold-restarted before background restore finished, recreate with answer in one PUT.
    const fresh = _tmGetBook(book.id, book);
    if(_tmIsPublicSample(fresh) && tm && tm.question){
      res = await api('/api/books/' + encodeURIComponent(book.id) + '/tomorrow', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          chapter_id: tm.chapter_id,
          question: tm.question,
          start_page: tm.start_page,
          end_page: tm.end_page,
          source_page: tm.source_page,
          block_idx: tm.block_idx ?? null,
          quote: tm.quote || '',
          origin: tm.origin || 'user',
          language_code: tm.language_code || 'en-IN',
          answer: answerText,
        }),
      });
    } else {
      throw err;
    }
  }
  if(op === _tmBookOpSeq[book.id]){
    _tmSetBookTomorrow(book.id, res.tomorrow);
  }
  return res.tomorrow;
}

async function _tmClearOnServer(book, queueForHome = false){
  const op = (_tmBookOpSeq[book.id] = (_tmBookOpSeq[book.id] || 0) + 1);
  if(_tmIsPublicSample(book)) _tmRememberSample(book, null);
  const req = api('/api/books/' + encodeURIComponent(book.id) + '/tomorrow', { method: 'DELETE' });
  if(queueForHome) _tmQueueForHomeSync(req);
  await req;
  if(op === _tmBookOpSeq[book.id]){
    _tmSetBookTomorrow(book.id, null);
  }
}

function _tmSyncSampleAfterColdRestart(){
  if(!_tmIsPublic() || !Array.isArray(state.lib?.books)) return;
  const cachedAll = _tmReadSampleStore();
  for(const b of state.lib.books){
    if(!b.sample || !b.next_chapter_id || b.tomorrow) continue;
    const entry = cachedAll[b.id];
    if(!entry || !entry.question || !_tmValidChapterId(entry.chapter_id) || !entry.chapter_id.startsWith(b.id + '_')) continue;
    if(_tmSampleRestoring[b.id]) continue;
    const opBefore = _tmBookOpSeq[b.id] || 0;
    const task = api('/api/books/' + encodeURIComponent(b.id) + '/tomorrow', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chapter_id: entry.chapter_id,
        question: entry.question,
        start_page: entry.start_page,
        end_page: entry.end_page,
        source_page: entry.source_page,
        block_idx: entry.block_idx ?? null,
        quote: entry.quote || '',
        origin: entry.origin || 'user',
        language_code: entry.language_code || 'en-IN',
        answer: entry.answer || '',
      }),
    }).then(res => {
      if((_tmBookOpSeq[b.id] || 0) === opBefore && res?.tomorrow){
        _tmSetBookTomorrow(b.id, res.tomorrow);
      }
      return res?.tomorrow || null;
    }).catch(() => null).finally(() => {
      delete _tmSampleRestoring[b.id];
    });
    _tmSampleRestoring[b.id] = task;
  }
}

/* ==================== PUBLIC INTEGRATION 1: READING-END DIALOG ==================== */
function tomorrowEnd(r, book){
  if(_tmEndAbort){ try{ _tmEndAbort.abort(); } catch(_){} _tmEndAbort = null; }
  const endRoot = $('#readingEnd');
  if(!r || !book || !book.next_chapter_id || !endRoot) return;

  const ch = r.chapter;
  if(!ch) return;

  const startPage = Math.max(ch.start_page, Math.min(ch.end_page, Math.min(r.firstPage || r.page, r.page)));
  const endPage = Math.max(startPage, Math.min(ch.end_page, r.page));
  const langCode = (typeof state !== 'undefined' && state.readLang) || 'en-IN';
  const live = Boolean(state.lib?.live_api_configured);

  const prevExisting = endRoot.querySelector('#tomorrowEnd');
  if(prevExisting) prevExisting.remove();

  const host = document.createElement('section');
  host.className = 'tm-end';
  host.id = 'tomorrowEnd';
  host.setAttribute('aria-live', 'polite');
  const foot = endRoot.querySelector('.dialog-foot');
  if(foot) endRoot.insertBefore(host, foot);
  else endRoot.appendChild(host);

  const seq = ++_tmEndSeq;
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  _tmEndAbort = controller;

  const onDialogClose = () => {
    if(seq === _tmEndSeq && controller){
      try{ controller.abort(); } catch(_){}
      if(_tmEndAbort === controller) _tmEndAbort = null;
    }
  };
  dialog.addEventListener('close', onDialogClose, { once: true });

  const alive = () => (
    seq === _tmEndSeq &&
    typeof dialog !== 'undefined' && dialog.open &&
    host.isConnected &&
    state.reader === r &&
    state.view === 'reader'
  );

  let saved = _tmEffective(_tmGetBook(book.id, book));
  if(saved && _tmSeen(saved)) saved = null; // Already asked, so make room for a new one.
  let suggestion = null;
  let anchor = {
    source_page: endPage,
    block_idx: null,
    quote: '',
    anchored_to_bookmark: false,
  };
  let mode = live ? 'loading' : (saved ? 'saved' : 'idle');
  let draft = '';
  let statusMsg = '';
  let statusOk = false;
  let busy = false;
  let returnMode = mode;
  // A question the reader wrote and has not come back to yet stays put.
  const replaceable = () => !saved || saved.origin === 'ai';

  async function carry(){
    busy = true;
    mode = 'suggested';
    renderPanel();
    try{
      saved = await _tmSaveToServer(_tmGetBook(book.id, book), {
        chapter_id: ch.id,
        question: suggestion.question,
        start_page: startPage,
        end_page: endPage,
        source_page: suggestion.source_page || anchor.source_page,
        block_idx: suggestion.block_idx ?? null,
        quote: suggestion.quote || '',
        origin: 'ai',
        language_code: suggestion.language_code || langCode,
      }, true);
      mode = 'saved';
    } catch(err){ statusMsg = err.message; }
    busy = false;
    if(alive()) renderPanel();
    else _tmSyncShelfQuietly();
  }

  function renderPanel(){
    if(!alive()) return;
    const rangeTxt = _tmPageLabel(startPage, endPage);
    const anchorNote = anchor.anchored_to_bookmark
      ? `Your bookmark · p. ${anchor.source_page}`
      : `From ${rangeTxt}`;

    if(mode === 'loading'){
      host.innerHTML = `
        <div class="tm-head">
          <span class="tm-eyebrow">Tomorrow’s bookmark</span>
          <span class="tm-pages">${esc(rangeTxt)}</span>
        </div>
        <p class="tm-end-note">Finding a question to leave you with…</p>
        ${saved ? `<p class="tm-end-current">Saved now · <em>${esc(saved.question)}</em></p>` : ''}
        <div class="tm-actions">
          <button type="button" class="link" id="tmWriteBtn">Write your own</button>
          ${saved ? '<button type="button" class="link tm-muted-btn" id="tmClearBtn">Clear saved</button>' : ''}
        </div>`;
    } else if(mode === 'suggested' && suggestion){
      host.innerHTML = `
        <div class="tm-head">
          <span class="tm-eyebrow">A question from Folio</span>
          <span class="tm-pages">p. ${suggestion.source_page}</span>
        </div>
        <p class="tm-end-q">${esc(suggestion.question)}</p>
        ${saved ? `<p class="tm-end-current">You’re carrying <em>${esc(saved.question)}</em></p>` : ''}
        <p class="tm-status ${statusOk ? 'ok' : ''}" role="status">${esc(statusMsg)}</p>
        <div class="tm-actions">
          <button type="button" class="link tm-save-btn" id="tmAcceptBtn" ${busy ? 'disabled' : ''}>${busy ? 'Keeping it…' : saved ? 'Carry this one instead' : 'Ask me next time'}</button>
          <button type="button" class="link" id="tmWriteBtn" ${busy ? 'disabled' : ''}>Write my own</button>
        </div>`;
    } else if(mode === 'compose'){
      host.innerHTML = `
        <div class="tm-head">
          <span class="tm-eyebrow">Tomorrow’s bookmark</span>
          <span class="tm-pages">${esc(anchorNote)}</span>
        </div>
        <textarea id="tmQuestionInput" class="tm-field" rows="2" maxlength="280" aria-label="Question for tomorrow" placeholder="What are you wondering?">${esc(draft)}</textarea>
        <p class="tm-status ${statusOk ? 'ok' : ''}" role="status">${esc(statusMsg)}</p>
        <div class="tm-actions">
          <button type="button" class="link tm-save-btn" id="tmSaveCustomBtn" ${busy ? 'disabled' : ''}>Ask me next time</button>
          <button type="button" class="link tm-muted-btn" id="tmCancelWriteBtn" ${busy ? 'disabled' : ''}>Cancel</button>
        </div>`;
    } else if(mode === 'saved' && saved){
      const sameSitting = saved.chapter_id === ch.id && saved.end_page === endPage;
      host.innerHTML = `
        <div class="tm-head">
          <span class="tm-eyebrow">${saved.origin === 'ai' ? 'A question from Folio' : 'Your question'}</span>
          <span class="tm-pages">p. ${saved.source_page || endPage}</span>
        </div>
        <p class="tm-end-q">${esc(saved.question)}</p>
        <p class="tm-end-note">Waiting for you before your next page.</p>
        <p class="tm-status ${statusOk ? 'ok' : ''}" role="status">${esc(statusMsg)}</p>
        <div class="tm-actions">
          <button type="button" class="link" id="tmEditBtn" ${busy ? 'disabled' : ''}>${sameSitting && saved.origin === 'user' ? 'Edit' : 'Write my own'}</button>
          ${suggestion && suggestion.question !== saved.question ? `<button type="button" class="link tm-save-btn" id="tmUseSuggestionBtn" ${busy ? 'disabled' : ''}>Use Folio’s</button>` : ''}
          <button type="button" class="link tm-muted-btn" id="tmClearBtn" ${busy ? 'disabled' : ''}>Don’t ask</button>
        </div>`;
    } else {
      const promptLine = anchor.anchored_to_bookmark
        ? `Leave yourself a question about the passage you kept on p. ${anchor.source_page}.`
        : 'Wondering about something? Folio will ask you before your next page.';
      host.innerHTML = `
        <div class="tm-head">
          <span class="tm-eyebrow">Tomorrow’s bookmark</span>
          <span class="tm-pages">${esc(rangeTxt)}</span>
        </div>
        <p class="tm-end-note">${esc(promptLine)}</p>
        <p class="tm-status ${statusOk ? 'ok' : ''}" role="status">${esc(statusMsg)}</p>
        <div class="tm-actions">
          <button type="button" class="link tm-save-btn" id="tmWriteBtn" ${busy ? 'disabled' : ''}>Write a question</button>
        </div>`;
    }

    wirePanel();
  }

  function wirePanel(){
    const writeBtn = host.querySelector('#tmWriteBtn');
    if(writeBtn){
      writeBtn.onclick = () => {
        returnMode = mode === 'loading' ? (saved ? 'saved' : 'idle') : mode;
        draft = '';
        statusMsg = '';
        statusOk = false;
        mode = 'compose';
        renderPanel();
        host.querySelector('#tmQuestionInput')?.focus();
      };
    }

    const editBtn = host.querySelector('#tmEditBtn');
    if(editBtn){
      editBtn.onclick = () => {
        const sameSitting = saved && saved.chapter_id === ch.id && saved.end_page === endPage;
        returnMode = 'saved';
        draft = sameSitting && saved.origin === 'user' ? (saved.question || '') : '';
        statusMsg = '';
        statusOk = false;
        mode = 'compose';
        renderPanel();
        const inp = host.querySelector('#tmQuestionInput');
        if(inp){ inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }
      };
    }

    const cancelBtn = host.querySelector('#tmCancelWriteBtn');
    if(cancelBtn){
      cancelBtn.onclick = () => {
        statusMsg = '';
        statusOk = false;
        mode = saved ? 'saved' : (suggestion ? 'suggested' : (returnMode === 'compose' ? 'idle' : returnMode));
        renderPanel();
      };
    }

    const inp = host.querySelector('#tmQuestionInput');
    if(inp){
      inp.oninput = () => { draft = inp.value; };
      inp.onkeydown = (ev) => {
        if((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter'){
          ev.preventDefault();
          host.querySelector('#tmSaveCustomBtn')?.click();
        }
      };
    }

    const acceptBtn = host.querySelector('#tmAcceptBtn') || host.querySelector('#tmUseSuggestionBtn');
    if(acceptBtn && suggestion){
      acceptBtn.onclick = () => { if(!busy) carry(); };
    }

    const saveCustomBtn = host.querySelector('#tmSaveCustomBtn');
    if(saveCustomBtn){
      saveCustomBtn.onclick = async () => {
        if(busy) return;
        const text = (host.querySelector('#tmQuestionInput')?.value || draft || '').trim();
        draft = text;
        if(text.length < 4){
          statusMsg = 'Write a brief question before saving.';
          statusOk = false;
          renderPanel();
          host.querySelector('#tmQuestionInput')?.focus();
          return;
        }
        busy = true;
        statusMsg = '';
        renderPanel();
        try{
          const srcPage = anchor.source_page || endPage;
          const stored = await _tmSaveToServer(_tmGetBook(book.id, book), {
            chapter_id: ch.id,
            question: text,
            start_page: startPage,
            end_page: endPage,
            source_page: srcPage,
            block_idx: anchor.block_idx ?? null,
            quote: anchor.quote || '',
            origin: 'user',
            language_code: langCode,
          }, true);
          saved = stored;
          draft = stored.question;
          if(alive()){
            mode = 'saved';
            statusMsg = '';
            busy = false;
            renderPanel();
          } else {
            _tmSyncShelfQuietly();
          }
        } catch(err){
          if(alive()){
            busy = false;
            statusMsg = err.message;
            statusOk = false;
            renderPanel();
          } else {
            toast(err.message);
          }
        }
      };
    }

    const clearBtn = host.querySelector('#tmClearBtn');
    if(clearBtn){
      clearBtn.onclick = async () => {
        if(busy) return;
        busy = true;
        statusMsg = '';
        renderPanel();
        try{
          await _tmClearOnServer(_tmGetBook(book.id, book), true);
          saved = null;
          if(alive()){
            busy = false;
            mode = suggestion ? 'suggested' : 'idle';
            renderPanel();
          } else {
            _tmSyncShelfQuietly();
          }
        } catch(err){
          if(alive()){
            busy = false;
            statusMsg = err.message;
            statusOk = false;
            renderPanel();
          } else {
            toast(err.message);
          }
        }
      };
    }
  }

  renderPanel();

  // Fetch grounded source anchor (offline) or live spoiler-free suggestion strictly from [startPage..endPage].
  const opts = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ start_page: startPage, end_page: endPage, language_code: langCode }),
  };
  if(controller) opts.signal = controller.signal;

  api('/api/chapters/' + encodeURIComponent(ch.id) + '/tomorrow/suggest', opts)
    .then(res => {
      if(!alive()) return;
      if(res.mode === 'completed'){
        host.remove();
        return;
      }
      if(res.source_page){
        anchor = {
          source_page: res.source_page,
          block_idx: res.block_idx ?? null,
          quote: res.quote || '',
          anchored_to_bookmark: Boolean(res.anchored_to_bookmark),
        };
      }
      if(res.available && res.question){
        suggestion = res;
        // Never interrupt or steal focus while the reader is typing in the composer.
        if(mode === 'compose') return;
        if(replaceable() && saved?.question !== res.question){ carry(); return; }
        if(mode === 'loading' || mode === 'idle') mode = saved ? 'saved' : 'suggested';
        renderPanel();
      } else if(mode === 'loading'){
        mode = saved ? 'saved' : 'idle';
        renderPanel();
      } else if(mode === 'idle' && anchor.anchored_to_bookmark){
        renderPanel();
      }
    })
    .catch(err => {
      if(err?.name === 'AbortError' || !alive()) return;
      if(mode === 'loading'){
        mode = saved ? 'saved' : 'idle';
        renderPanel();
      }
    })
    .finally(() => {
      if(_tmEndAbort === controller) _tmEndAbort = null;
    });
}

/* ==================== PUBLIC INTEGRATION 2: SHELF HERO SNIPPET ==================== */
function tomorrowShelf(book){
  if(typeof state !== 'undefined' && state.view === 'recommend') return '';
  const tm = _tmEffective(book);
  if(!tm || !tm.question) return '';

  if(_tmMet(tm)) return ''; // Asked already. It lives in Notes now.
  if(tm.origin === 'ai' && book.bookmark) return ''; // The reader's own line comes first here.
  const cue = tm.answer ? '' : ' · Answer before you read on';
  const ansPreview = tm.answer
    ? `<span class="tm-shelf-ans">You said: ${esc(tm.answer)}</span>`
    : '';

  return `<button type="button" class="tm-shelf" id="tomorrowLink" data-book-id="${esc(book.id)}">
    <span class="tm-shelf-q">${esc(tm.question)}</span>
    ${ansPreview}
    <small class="tm-shelf-meta">${tm.origin === 'ai' ? 'Folio’s question' : 'Your question'}${tm.source_page ? ` · p. ${tm.source_page}` : ''}${cue}</small>
  </button>`;
}

/* ==================== PUBLIC INTEGRATION 3: SHELF WIRING & RETURN DIALOG ==================== */
function wireTomorrow(book){
  _tmSyncSampleAfterColdRestart();
  const btn = $('#tomorrowLink');
  if(!btn || !book) return;
  btn.addEventListener('click', () => {
    const freshBook = _tmGetBook(book.id, book);
    openTomorrowDialog(freshBook);
  });
}

// Which questions this reader has already met, so none is asked twice.
function _tmKey(tm){ return `${tm.chapter_id}:${tm.end_page}:${tm.question}`; }
function _tmMet(tm){
  return localValue('tomorrowSeen', {})[tm.chapter_id] === _tmKey(tm);
}
function _tmSeen(tm){ return Boolean(tm.answer) || _tmMet(tm); }
function _tmMarkSeen(tm){
  keepLocal('tomorrowSeen', { ...localValue('tomorrowSeen', {}), [tm.chapter_id]: _tmKey(tm) });
}

// Called before a book opens from the library. Returns true when a question comes first.
function askBeforeReading(bookId, chapterId, page, go){
  const book = _tmGetBook(bookId);
  const tm = _tmEffective(book);
  if(!tm || !tm.question || _tmSeen(tm)) return false;
  const next = _tmResolveResume(book, tm);
  // Only on the way to the next unread page, never when the reader chose another part of the book.
  if(chapterId !== next.chapterId || (page && next.page && page < next.page)) return false;
  openTomorrowDialog(book, go);
  return true;
}

const _TM_FORGOT = 'I don’t remember';

function openTomorrowDialog(book, go = null){
  const tm = _tmEffective(book);
  if(!book || !tm) return;
  const mine = tm.origin !== 'ai';
  const resume = _tmResolveResume(book, tm);
  const srcPage = tm.source_page || tm.end_page || tm.start_page;
  const open = go || (() => openChapter(book.id, resume.chapterId, resume.page));
  let answer = tm.answer || '';
  let draft = answer === _TM_FORGOT ? '' : answer;
  let passage = '';
  let error = '';

  showDialog(resume.page ? `Before page ${resume.page}` : 'Before you read on', '<div id="tomorrowDialog"></div>');
  const root = $('#tomorrowDialog');
  if(!root) return;
  const alive = () => dialog.open && root.isConnected;
  const readOn = () => { _tmMarkSeen(tm); dialog.close(); open(); };

  function ask(){
    root.innerHTML = `
      <p class="tm-meta-line">${mine ? 'You left yourself a question' : 'Folio has a question'} from page ${srcPage}</p>
      <h3 class="tm-question">${esc(tm.question)}</h3>
      <textarea id="tomorrowAnswer" class="tm-field" rows="2" maxlength="1200" aria-label="Your answer" placeholder="${mine ? 'What do you think now?' : 'Whatever comes to mind…'}">${esc(draft)}</textarea>
      <p class="tm-status" role="status">${esc(error)}</p>
      <div class="end-links">
        <button type="button" class="primary" id="tomorrowSaveAnswer">Answer</button>
        <button type="button" class="link" id="tomorrowForgot">${mine ? 'Show me the page' : _TM_FORGOT}</button>
        <button type="button" class="link" id="tomorrowSkip">Skip</button>
      </div>`;
    const field = root.querySelector('#tomorrowAnswer');
    field.oninput = () => { draft = field.value; };
    field.onkeydown = ev => {
      if((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter'){ ev.preventDefault(); root.querySelector('#tomorrowSaveAnswer').click(); }
    };
    root.querySelector('#tomorrowSaveAnswer').onclick = () => {
      if(draft.trim()) settle(draft.trim());
      else { error = 'Write a few words, or skip.'; ask(); root.querySelector('#tomorrowAnswer').focus(); }
    };
    root.querySelector('#tomorrowForgot').onclick = () => settle(mine ? '' : _TM_FORGOT);
    root.querySelector('#tomorrowSkip').onclick = readOn;
  }

  function settle(text){
    answer = text;
    error = '';
    _tmMarkSeen(tm);
    reveal();
    if(text && text !== tm.answer) _tmSaveAnswerToServer(book, tm, text).catch(err => {
      error = 'Couldn’t save your answer. ' + err.message;
      if(alive()) reveal(); else toast(error);
    });
  }

  function marked(){
    const text = passage || tm.quote, at = text.indexOf(tm.quote);
    return at < 0 ? `<mark>${esc(tm.quote)}</mark>`
      : `${esc(text.slice(0, at))}<mark>${esc(tm.quote)}</mark>${esc(text.slice(at + tm.quote.length))}`;
  }

  function reveal(){
    root.innerHTML = `
      <p class="tm-meta-line">${esc(tm.question)}</p>
      ${answer && answer !== _TM_FORGOT ? `<p class="tm-said">“${esc(answer)}”</p>` : ''}
      ${tm.quote ? `<div class="tm-line"><small>${mine ? 'Where you left off, page' : 'Page'} ${srcPage}</small><p>${marked()}</p></div>` : ''}
      <p class="tm-status" role="status">${esc(error)}</p>
      <div class="end-links">
        <button type="button" class="primary" id="tomorrowContinue">${resume.page ? `Read on from page ${resume.page}` : 'Read on'} ${icon('arrow')}</button>
        <button type="button" class="link" id="tomorrowSource">See page ${srcPage}</button>
      </div>`;
    root.querySelector('#tomorrowContinue').onclick = readOn;
    root.querySelector('#tomorrowSource').onclick = () => {
      dialog.close();
      openChapter(book.id, tm.chapter_id, srcPage, false, null, { page: srcPage, block_idx: tm.block_idx ?? null });
    };
  }

  dialog.addEventListener('close', () => {
    if(state.view === 'shelf' && !state.query) render();
  }, { once: true });

  if(answer) reveal(); else ask();
  if(tm.quote && tm.block_idx != null){
    api(`/api/chapters/${encodeURIComponent(tm.chapter_id)}/blocks?page=${srcPage}`).then(res => {
      passage = res.blocks?.[tm.block_idx]?.text || '';
      if(alive() && root.querySelector('.tm-line')) reveal();
    }).catch(() => {});
  }
}

/* ==================== NOTES: everything kept, from every book ==================== */
async function openNotesDialog(){
  const recs = state.lib?.recalls || [];
  showDialog('Your notes', '<div id="allNotes"><p role="status">Opening your notes…</p></div>');
  const root = $('#allNotes');
  let data;
  try{ data = await api('/api/notes'); }
  catch(err){
    if(!root.isConnected) return;
    root.innerHTML = `<p role="alert">Couldn’t open your notes. ${esc(err.message)}</p><button type="button" class="link">Try again</button>`;
    root.querySelector('button').onclick = openNotesDialog;
    return;
  }
  if(!root.isConnected) return;
  const lines = [...data.highlights, ...data.kept.filter(k =>
    !data.highlights.some(h => h.book_id === k.book_id && h.page === k.page && h.quote === k.quote))];
  const said = q => /^['‘"“]/.test(q) ? `<q class="bare">${esc(q)}</q>` : `<q>${esc(q)}</q>`;
  const where = n => `${esc(n.book_title)} · p. ${n.page}`;
  const section = (title, items) => items.length ? `<section><h3>${title}</h3>${items.join('')}</section>` : '';
  const some = lines.length || recs.length || data.questions.length;
  root.innerHTML = `
    ${some ? `<p class="dialog-sub">${state.publicMode ? 'The demo keeps these for seven days. Open a book’s notebook to download them.'
      : 'Reflections are also saved as Markdown in ' + esc((state.lib?.memory_dir || '').replace(/^\/Users\/[^/]+/, '~'))}</p>`
      : '<p>Lines you highlight and things you remember will be here.</p>'}
    ${section('Lines you kept', lines.map((n, i) => `
      <button type="button" class="note-row" data-line="${i}">${said(n.quote)}${n.note ? `<span>${esc(n.note)}</span>` : ''}<small>${where(n)}</small></button>`))}
    ${section('What stayed with you', recs.map((r, i) => `
      <button type="button" class="note-row" data-open-note="${i}"><span class="said">${esc(r.transcript)}</span><small>${esc(r.book_title)} · ${esc(cleanChapterTitle(r.chapter_title))}</small></button>`))}
    ${section('Questions you came back to', data.questions.map((n, i) => `
      <button type="button" class="note-row" data-question="${i}"><strong>${esc(n.question)}</strong><span>${n.answer === _TM_FORGOT ? 'You’d forgotten.' : 'You said: ' + esc(n.answer)}</span>${n.quote ? said(n.quote) : ''}<small>${where(n)}</small></button>`))}
    ${some ? `<div class="note-books">${[...new Map([...lines, ...recs, ...data.questions].map(n => [n.book_id, n.book_title]))].map(([id, title]) =>
      `<button type="button" class="link" data-notebook="${esc(id)}">${esc(title)} notebook</button>`).join('')}</div>` : ''}`;
  const jump = n => {
    dialog.close();
    openChapter(n.book_id, n.chapter_id, n.page, false, null,
      { annotation: n.id, chapter_id: n.chapter_id, page: n.page, block_idx: n.block_idx ?? null, passage: n.quote });
  };
  root.querySelectorAll('[data-line]').forEach(b => { b.onclick = () => jump(lines[b.dataset.line]); });
  root.querySelectorAll('[data-question]').forEach(b => { b.onclick = () => jump(data.questions[b.dataset.question]); });
  root.querySelectorAll('[data-open-note]').forEach(b => { b.onclick = () => { dialog.close(); openSavedNote(recs[b.dataset.openNote]); }; });
  root.querySelectorAll('[data-notebook]').forEach(b => { b.onclick = () => openNotebook(_tmGetBook(b.dataset.notebook, { id: b.dataset.notebook })); });
}
