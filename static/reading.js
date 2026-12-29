// Page saves stay ordered even when a reader turns several pages quickly.
let progressSave = Promise.resolve();
function persistPageProgress(chapterId, page){
  rememberSample(chapterId, {page});
  progressSave = progressSave.then(() => api('/api/chapters/' + chapterId + '/progress', {
    method:'POST', keepalive:true, headers:{'Content-Type':'application/json'}, body:JSON.stringify({page}),
  })).catch(err => { toast('Couldn’t save your page. ' + err.message); return null; });
  return progressSave;
}

function isEpub(book){
  return /\.epub$/i.test(book.filename || '');
}

function stylePage(){
  const shell = $('.shell');
  if(!shell) return;
  shell.dataset.face = localValue('face','book');
  shell.dataset.measure = localValue('measure','normal');
  shell.dataset.theme = localValue('theme','paper');
  shell.style.setProperty('--size', Number(localValue('size',20))+'px');
  shell.style.setProperty('--leading', Number(localValue('leading',1.65)));
}

// A touch in the margins, moving toward the top edge or tabbing restores the toolbar.
let hideTools;
function revealTools(){
  const shell = $('.shell.focus');
  if(!shell) return;
  shell.classList.remove('quiet');
  clearTimeout(hideTools);
  hideTools = setTimeout(() => {
    if(!shell.querySelector('.tool :focus-visible')) shell.classList.add('quiet');
  }, 2400);
}
document.addEventListener('pointermove', e => {
  if(e.pointerType === 'mouse' && e.clientY < 95) revealTools();
});
document.addEventListener('pointerdown', revealTools, {passive:true});
document.addEventListener('focusin', e => { if(e.target.closest('.tool')) revealTools(); });

function wireReaderTools(r){
  stylePage();
  const shell = $('.shell');
  shell.classList.toggle('focus',!!r.focus);
  if(r.focus) revealTools();
  $('#focusMode').onclick = e => {
    r.focus = !r.focus;
    shell.classList.toggle('focus',r.focus);
    e.currentTarget.setAttribute('aria-pressed',String(r.focus));
    if(r.focus){
      revealTools();
      toast('Focus mode · Tap the margin or press F to bring back controls.',2200);
    }
  };
  $('#contents').onclick = () => openContents(r);
  $('#openNotebook').onclick = () => openNotebook(r.book);
  $('#listenBook').addEventListener('click', () => interruptPace(r));
  $('#pauseHere')?.addEventListener('click', () => finishReading(r));
  const main = $('.reading');
  if(!r.entered){
    r.entered = true;
    main.classList.add('arriving');
  }
}

function showAppearance(){
  const r = state.reader;
  const choices = (key, label, options, fallback) =>
    `<div class="type-label">${label}</div><div class="durations" role="group" aria-label="${label}">
      ${Object.entries(options).map(([value,name]) =>
        `<button data-${key}="${value}" aria-pressed="${localValue(key,fallback)===value}">${name}</button>`).join('')}</div>`;
  showDialog('Reading settings', `<section class="appearance">
    <div id="typeSample" aria-hidden="true"></div>
    ${choices('theme','Page colour',{paper:'Paper',wheat:'Wheat',night:'Night'},'paper')}
    ${choices('face','Typeface',{book:'Book',classic:'Classic',sans:'Sans'},'book')}
    ${choices('measure','Line length',{narrow:'Short',normal:'Regular',wide:'Long'},'normal')}
    <label>Text size <input id="textSize" type="range" min="16" max="30" value="${Number(localValue('size',20))}"></label>
    <label>Line spacing <input id="lineSpacing" type="range" min="1.35" max="2.1" step=".05" value="${Number(localValue('leading',1.65))}"></label>
    <p>Changing the type opens clean text. Switch back to the original PDF for figures and its own formatting.</p>
    <div class="actions"><button id="applyType" class="primary">Done</button></div>
  </section>`);
  const sample = $('#typeSample');
  sample.textContent = r.pageBlocks[r.page]?.blocks[0]?.text || cleanChapterTitle(r.chapter.title);
  const preview = () => {
    const shell = $('.shell');
    for(const key of ['face','measure','theme']) sample.dataset[key] = shell.dataset[key];
    for(const prop of ['--size','--leading']) sample.style.setProperty(prop, shell.style.getPropertyValue(prop));
  };
  const update = text => {
    if(text && !r.clean) $('#toggleCleanBtn').click();
    stylePage(); preview();
  };
  for(const key of ['theme','face','measure']){
    const buttons = dialog.querySelectorAll('[data-'+key+']');
    buttons.forEach(btn => btn.onclick = () => {
      buttons.forEach(b => b.setAttribute('aria-pressed', b === btn));
      keepLocal(key, btn.dataset[key]);
      update(key !== 'theme');
    });
  }
  $('#textSize').oninput = $('#lineSpacing').oninput = () => {
    keepLocal('size', Number($('#textSize').value));
    keepLocal('leading', Number($('#lineSpacing').value));
    update(true);
  };
  preview();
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
    endSitting(r, true);
    const book = state.lib.books.find(b => b.id === r.book.id);
    const next = end ? r.book.chapters.find(c => c.id === book.next_chapter_id) : r.chapter;
    if(!next) return await finale(r, book);
    const title = end ? 'Chapter finished' : 'A good place to pause';
    const label = end ? 'Next chapter' : 'Keep reading';
    const status = end ? 'Up next · ' + cleanChapterTitle(next.title) : 'Next time, start on page ' + (r.page + 1) + '.';
    showDialog(title, `<div id="readingEnd">
      <p>${esc(book.title)} · ${book.completed_chapters} of ${book.chapter_count} chapters</p>
      <div class="chapter-line" style="--n:${book.chapter_count}"><i style="width:${100*book.completed_chapters/book.chapter_count}%"></i></div>
      <h3>${esc(status)}</h3>
      <div class="end-links">
        <button class="primary" id="nextChapter">${label} ${icon('arrow')}</button>
        <button class="link" id="endRecall">What stayed with you?</button>
      </div>
      <div class="dialog-foot">
        <button id="planNext">Plan the next read</button>
        <button id="endEdition">Notebook</button>
        <button id="finishedHome">Back to library</button>
        ${end ? '<button id="undoFinish">Undo finish</button>' : ''}
      </div></div>`);
    $('#endEdition').onclick = () => openNotebook(book);
    tomorrowEnd(r, book);
    $('#nextChapter').onclick = () => {
      dialog.close();
      openChapter(book.id, next.id, end ? null : r.page + 1);
    };
    $('#endRecall').onclick = () => { dialog.close(); $('#openRecallBtn').click(); };
    $('#finishedHome').onclick = () => { dialog.close(); goHome(); };
    $('#planNext').onclick = () => openPlanner(book, suggestedMinutes(book));
    if(end) $('#undoFinish').onclick = () => undoFinish(r).catch(err => { $('#readingEnd p').textContent = err.message; });
  } catch(err){ toast(err.message); }
  finally { r.saving = false; }
}

async function undoFinish(r){
  state.lib = await api('/api/chapters/' + r.chapter.id + '/reopen', {method:'POST'});
  rememberSample(r.chapter.id, {done:false,page:r.page});
  r.chapter.completed_at = null;
  dialog.close();
  render();
}

// The last page. The book closes, every page edge is lit, and what the reader kept comes with it.
async function finale(r, book){
  const ed = await api('/api/books/' + book.id + '/edition');
  if(state.reader !== r || state.view !== 'reader') return;
  // Dialogue brings its own quotation marks.
  const bare = t => t.replace(/^['‘"“](.*)['’"”]$/s, '$1');
  const line = k => `<li><q>${esc(bare(k.text))}</q><small>${k.note ? esc(k.note) + ' · ' : ''}p. ${k.page}</small></li>`;
  const said = k => `<li class="said"><p>${esc(k.text)}</p><small>What stayed with you · ${esc(k.page)}</small></li>`;
  const mark = state.lib.books.find(b => b.id === book.id)?.bookmark;
  const lines = ed.kept.filter(k => k.kind === 'line'), words = ed.kept.filter(k => k.kind === 'said');
  if(mark?.passage && !lines.some(k => k.text.includes(mark.passage) || mark.passage.includes(k.text)))
    lines.unshift({text:mark.passage, page:mark.page, note:''});
  const carried = ed.carried.filter(c => c.answer).sort((a,b) => b.forgot - a.forgot).slice(0,2).map(c => `<li class="said"><p>${esc(c.question)}</p>
    <small>${c.forgot ? 'You’d forgotten. “' + esc(c.quote) + '”' : 'You said: ' + esc(c.answer)} · p. ${c.page}</small></li>`).join('');
  const kept = lines.slice(0,3).map(line).join('') + carried + words.slice(-2).map(said).join('');
  const left = unfinishedBooks(state.lib).length;
  showDialog('Finished', `<div id="readingEnd" class="finale">
    ${jacket(book, book.pages, 1, book.pages)}
    <div>
      <p class="finale-date">${esc(ed.finished_on)}</p>
      <h1>You finished<br><em>${esc(book.title)}</em></h1>
      ${kept ? `<h2>What you kept</h2><ul>${kept}</ul>` : '<p class="finale-none">What’s the one thing you’d tell a friend about it? Say it now and it goes in your edition.</p>'}
      <div class="end-links">
        <button class="primary" id="${kept ? 'takeEdition' : 'endRecall'}">${kept ? 'Keep your edition' : 'What stayed with you?'} ${icon('arrow')}</button>
        <button class="link" id="${kept ? 'endRecall' : 'takeEdition'}">${kept ? 'Add what stayed with you' : 'Keep your edition'}</button>
      </div>
      <div class="dialog-foot">
        <button id="endEdition">Notebook</button>
        <button id="nextChapter">${left ? left + ' still unfinished' : 'Back to library'}</button>
        <button id="undoFinish">Undo finish</button>
      </div>
    </div></div>`);
  dialog.classList.add('is-finale');
  dialog.addEventListener('close', () => dialog.classList.remove('is-finale'), {once:true});
  dress(book, dialog);
  $('#takeEdition').onclick = () => { location.href = '/api/books/' + book.id + '/edition.pdf'; };
  $('#endEdition').onclick = () => { dialog.classList.remove('is-finale'); openNotebook(book); };
  $('#endRecall').onclick = () => { dialog.close(); $('#openRecallBtn').click(); };
  $('#nextChapter').onclick = () => { dialog.close(); goHome(); };
  $('#undoFinish').onclick = () => undoFinish(r).catch(err => toast(err.message));
}

async function uploadSelection(event){
  const files = [...event.target.files];
  if(!files.length) return;
  event.target.value = '';
  showDialog('Add to your library', `<p>${files.length} selected. ${state.publicMode ? 'They go to the demo server, which deletes them seven days after your last visit. Use non-sensitive PDFs or DRM-free EPUBs only.' : 'Copies stay in your local Folio library.'} ${state.lib.live_api_configured || state.publicMode ? 'Sarvam receives filenames and excerpts for sorting and chapter detection.' : 'Sorting is offline.'}</p>
    <div id="uploadRows">${files.map(f => `<div class="audit-row"><div><strong>${esc(f.name)}</strong><small>${(f.size/1048576).toFixed(1)} MB</small></div></div>`).join('')}</div>
    <div class="dialog-foot"><span role="status" id="uploadStatus">15 MB per file</span><button class="primary" id="sortFiles">Sort files</button></div>`);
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

// Restore the sample shelf after the demo server loses it.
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
