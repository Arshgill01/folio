// Page saves stay ordered even when a reader turns several pages quickly.
let progressSave = Promise.resolve();
function persistPageProgress(chapterId, page){
  rememberSample(chapterId, {page});
  progressSave = progressSave.then(() => api('/api/chapters/' + chapterId + '/progress', {
    method:'POST', keepalive:true, headers:{'Content-Type':'application/json'}, body:JSON.stringify({page}),
  })).catch(err => { toast('Couldn’t save your page. ' + err.message); return null; });
  return progressSave;
}

function showAppearance(){
  const r = state.reader;
  const theme = localValue('theme', 'paper');
  showDialog('Reading settings', `<section class="appearance">
    <label>Page colour</label>
    <div class="durations">${['paper','wheat','night'].map(t =>
      `<button data-theme="${t}" aria-pressed="${theme===t}">${t[0].toUpperCase()+t.slice(1)}</button>`).join('')}</div>
    <label>Text size <input id="textSize" type="range" min="16" max="30" value="${Number(localValue('size',20))}"></label>
    <label>Line spacing <input id="lineSpacing" type="range" min="1.35" max="2.1" step=".05" value="${Number(localValue('leading',1.65))}"></label>
    <p>Text settings apply in clean text. Switch back to the PDF for figures and original formatting.</p>
    <div class="actions"><button id="applyType" class="primary">Done</button></div>
  </section>`);
  const choices = dialog.querySelectorAll('[data-theme]');
  choices.forEach(btn => btn.onclick = () => {
    choices.forEach(b => b.setAttribute('aria-pressed', b === btn));
    keepLocal('theme', btn.dataset.theme);
    render();
  });
  $('#textSize').oninput = $('#lineSpacing').oninput = () => {
    keepLocal('size', Number($('#textSize').value));
    keepLocal('leading', Number($('#lineSpacing').value));
    r.clean = true;
    render();
    fetchReflow();
    if(state.readLang !== 'en-IN') fetchPageTranslation(r.page, state.readLang);
  };
  $('#applyType').onclick = () => dialog.close();
}

function memoryLink(mark){
  return `<button class="shelf-memory" id="memoryLink">
    <span>“${esc(mark.passage)}”</span><small>Your bookmark · p. ${mark.page} · Revisit passage</small>
  </button>`;
}

function revisit(mark, book){
  showDialog('Your bookmark', `<div id="keepPassage">
    <p>${esc(book.title)} · p. ${mark.page}</p>
    <blockquote>“${esc(mark.passage)}”</blockquote>
    <div class="end-links">
      <button class="primary" id="resumeMark">Continue reading ${icon('arrow')}</button>
      <button id="sourceMark">View page ${mark.page}</button>
      <button id="forgetMark">Remove</button>
    </div></div>`);
  $('#resumeMark').onclick = () => { dialog.close(); openChapter(book.id, book.next_chapter_id || mark.chapter_id); };
  $('#sourceMark').onclick = () => {
    dialog.close();
    openChapter(book.id, mark.chapter_id, mark.page, false, null, mark);
  };
  $('#forgetMark').onclick = async () => {
    try{
      await saveBookmark(mark.chapter_id, mark.page, null);
      dialog.close();
      render();
    } catch(err){ $('#keepPassage p').textContent = err.message; }
  };
}

async function saveBookmark(chapter, page, index){
  state.lib = await api('/api/chapters/' + chapter + '/bookmark', {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({page,block_idx:index})
  });
  const journal = localValue('sampleReading', {});
  const book = state.lib.books.find(b => b.sample && chapter.startsWith(b.id + '_'));
  if(book && state.publicMode){
    for(const id in journal) if(id.startsWith(book.id + '_')) delete journal[id].mark;
    journal[chapter] = {...journal[chapter],mark:index === null ? null : {id:chapter,page,block_idx:index}};
    keepLocal('sampleReading', journal);
  }
}

async function finishReading(r){
  if(r.saving) return;
  r.saving = true;
  const end = r.page === r.chapter.end_page;
  try{
    await progressSave;
    if(end){
      state.lib = await api('/api/chapters/' + r.chapter.id + '/finish', {method:'POST'});
      rememberSample(r.chapter.id, {done:true});
      r.chapter.completed_at = true;
    } else {
      if(!await persistPageProgress(r.chapter.id, r.page + 1)) return;
      state.lib = await api('/api/library');
    }
    if(state.reader !== r || state.view !== 'reader') return;
    stopRecapAudio();
    const book = state.lib.books.find(b => b.id === r.book.id);
    const next = end ? r.book.chapters.find(c => c.id === book.next_chapter_id) : r.chapter;
    const title = !next ? 'Book finished' : end ? 'Chapter finished' : 'A good place to pause';
    const label = !next ? 'Choose another book' : end ? 'Next chapter' : 'Keep reading';
    const status = !next ? 'You finished all ' + book.chapter_count + ' chapters.' :
      end ? 'Up next · ' + cleanChapterTitle(next.title) : 'Next time, start on page ' + (r.page + 1) + '.';
    showDialog(title, `<div id="readingEnd">
      <p>${esc(book.title)} · ${book.completed_chapters} of ${book.chapter_count} chapters</p>
      <div class="chapter-line"><i style="width:${100*book.completed_chapters/book.chapter_count}%"></i></div>
      <h3>${esc(status)}</h3>
      <div class="end-links">
        <button class="primary" id="nextChapter">${label} ${icon('arrow')}</button>
        <button class="link" id="endRecall">What stayed with you?</button>
      </div>
      <div class="dialog-foot">
        ${next ? '<button id="planNext">Plan the next read</button>' : ''}
        <button id="finishedHome">Back to library</button>
        ${end ? '<button id="undoFinish">Undo finish</button>' : ''}
      </div></div>`);
    $('#nextChapter').onclick = () => {
      dialog.close();
      if(!next) goHome();
      else openChapter(book.id, next.id, end ? null : r.page + 1);
    };
    $('#endRecall').onclick = () => { dialog.close(); $('#openRecallBtn').click(); };
    $('#finishedHome').onclick = () => { dialog.close(); goHome(); };
    if(next) $('#planNext').onclick = () => openPlanner(book);
    if(end) $('#undoFinish').onclick = async () => {
      try{
        state.lib = await api('/api/chapters/' + r.chapter.id + '/reopen', {method:'POST'});
        rememberSample(r.chapter.id, {done:false,page:r.page});
        r.chapter.completed_at = null;
        dialog.close();
        render();
      } catch(err){ $('#readingEnd p').textContent = err.message; }
    };
  } catch(err){ toast(err.message); }
  finally { r.saving = false; }
}

async function uploadSelection(event){
  const files = [...event.target.files];
  if(!files.length) return;
  event.target.value = '';
  showDialog('Sort these PDFs', `<p>${files.length} selected. ${state.publicMode ? 'Files go to the temporary demo server. Use non-sensitive PDFs only.' : 'Copies stay in your local Folio library.'} ${state.lib.live_api_configured || state.publicMode ? 'Sarvam receives filenames and excerpts for sorting and chapter detection.' : 'Sorting is offline.'}</p>
    <div id="uploadRows">${files.map(f => `<div class="audit-row"><div><strong>${esc(f.name)}</strong><small>${(f.size/1048576).toFixed(1)} MB</small></div></div>`).join('')}</div>
    <div class="dialog-foot"><span role="status" id="uploadStatus">15 MB per file</span><button class="primary" id="sortFiles">Sort PDFs</button></div>`);
  const panel = $('#uploadRows'), status = $('#uploadStatus'), start = $('#sortFiles');
  start.onclick = async () => {
    start.disabled = true;
    start.textContent = 'Sorting…';
    let added = 0, filtered = 0, existing = 0, failed = 0;
    for(const [i,file] of files.entries()){
      if(!dialog.open || !panel.isConnected) break;
      status.textContent = `Sorting ${i+1} of ${files.length}`;
      const row = panel.children[i];
      try {
        if(file.size > 15*1024*1024) throw new Error('Too large · 15 MB maximum');
        const fd = new FormData();
        fd.append('file',file,file.name);
        const res = await api('/api/upload', {method:'POST',body:fd});
        state.lib = {...state.lib,...res.library};
        const book = res.book;
        const visible = state.lib.books.some(b => b.id === book.id);
        if(res.mode === 'duplicate') existing++;
        else if(visible) added++;
        else filtered++;
        row.querySelector('small').textContent = (res.mode === 'duplicate' ? 'Already indexed · ' : '') + (visible ? book.shelf_label : 'Filtered out');
        const action = document.createElement('button');
        action.className = 'link';
        action.textContent = visible ? 'Open' : 'Add to shelf';
        action.onclick = async () => {
          if(!visible){
            state.lib = await api('/api/books/' + book.id + '/override', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({override:'book'})});
            render();
          }
          openBookDialog(book.id);
        };
        row.append(action);
      } catch(err){
        failed++;
        row.querySelector('small').textContent = err.message;
      }
    }
    if(['shelf','recommend'].includes(state.view)){
      state.query = ''; state.filterShelf = 'all'; state.view = 'shelf'; render();
    }
    status.textContent = [added+' added', filtered+' filtered', existing ? existing+' already indexed' : '',failed ? failed+' failed' : ''].filter(Boolean).join(' · ');
    start.disabled = false;
    start.textContent = 'Done';
    start.onclick = () => dialog.close();
  };
}

// Restore the sample shelf after a temporary demo server goes to sleep.
// Only page coordinates are saved. Uploaded PDFs and personal notes stay out.
function rememberSample(id, values){
  if(!state.publicMode) return;
  const book = state.lib.books.find(b => b.sample && id.startsWith(b.id + '_'));
  if(!book) return;
  const journal = localValue('sampleReading', {});
  const entry = journal[id] || {};
  delete journal[id];
  journal[id] = {...entry,...values};
  keepLocal('sampleReading',journal);
}

async function restoreSamples(lib){
  if(!lib.public_mode || lib.books.some(b => b.sample && b.last_opened_at)) return lib;
  const journal = localValue('sampleReading',{});
  const samples = lib.books.filter(b => b.sample);
  const marks = {};
  let changed = false;
  for(const [id, entry] of Object.entries(journal)){
    const book = samples.find(b => id.startsWith(b.id + '_'));
    if(!book || !/^[a-z0-9]+_c[0-9]+$/.test(id)) continue;
    const url = '/api/chapters/' + id;
    if(entry.done) await api(url + '/finish', {method:'POST'});
    else if(entry.page) await api(url + '/progress', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({page:entry.page})});
    if(entry.mark !== undefined) marks[book.id] = entry.mark;
    changed = true;
  }
  for(const mark of Object.values(marks)){
    if(mark) await api('/api/chapters/'+mark.id+'/bookmark', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(mark)});
  }
  return changed ? api('/api/library') : lib;
}
