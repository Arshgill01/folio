// Keep the sample books out of any claims about the reader's own collection.
function unfinishedBooks(lib){
  const personal = lib.books.filter(b => !b.sample);
  const books = personal.length ? personal : lib.books;
  const minutes = b => pacedMinutes(b, b.remaining_minutes);
  return books.filter(b => b.next_chapter_id).sort((a,b) => minutes(a) - minutes(b));
}

function unfinishedShelf(lib){
  const books = unfinishedBooks(lib);
  if(!books.length) return '';
  const near = books[0];
  const count = books.length;
  const started = books.filter(b => b.last_opened_at).length;
  const context = near.sample ? 'Sample library' : started ? started + ' started here' : 'Your collection';
  return `<section class="wrap unfinished">
    <button id="unfinished" aria-haspopup="dialog">
      <span class="unfinished-count">${count} unfinished ${count === 1 ? 'book' : 'books'}</span>
      <span class="unfinished-meta">${context}</span>
      <span class="unfinished-near">Closest to finishing · <em>${esc(near.title)}</em> · ~${pacedMinutes(near,near.remaining_minutes)} min left</span>
      <span class="unfinished-action">Find time ${icon('arrow')}</span>
    </button>
  </section>`;
}

function wireUnfinished(){
  $('#unfinished')?.addEventListener('click', () => openUnfinished(state.lib));
}

function openUnfinished(lib){
  const books = unfinishedBooks(lib);
  let minutes = suggestedMinutes(books[0]);
  const started = b => b.completed_chapters || b.last_opened_at;
  const copies = b => lib.duplicates.filter(d => d.duplicate_of === b.id).length;
  const rows = books.map((b,i) => {
    const details = [b.completed_chapters ? `${b.completed_chapters} of ${b.chapter_count} chapters finished` :
      b.resume_page ? 'Opened to p. ' + b.resume_page : 'New to Folio'];
    if(copies(b)) details.push(copies(b)+1+' copies found');
    return `<button class="unfinished-row" data-index="${i}">
      <img src="${esc(b.cover_url)}" alt="">
      <span><strong>${esc(displayBookMeta(b).title)}</strong><small>${details.join(' · ')}</small></span>
      <span>~${pacedMinutes(b,b.remaining_minutes)} min ${icon('right')}</span>
    </button>`;
  });
  showDialog('The unfinished library', `<div id="timeLibrary">
    <p>${books[0].sample ? 'Try the sample shelf. Add your own books to see their reading times here.' :
      'Your books, in order of estimated time left. Folio only counts progress you’ve saved here.'}</p>
    <div class="durations" role="group" aria-label="Minutes per sitting">
      ${[5,10,15,25].map(n => `<button data-window="${n}" aria-pressed="${minutes===n}">${n} min</button>`).join('')}
    </div>
    <section id="nearBook" aria-live="polite"></section>
    <div class="unfinished-list">${rows.join('')}</div>
    ${books[0].sample ? '<button class="link" id="ownFolder">Add PDFs or EPUBs '+icon('folder')+'</button>' : ''}
  </div>`);
  const panel = $('#nearBook');
  let selected = 0, request = 0;
  async function fit(){
    const b = books[selected], token = ++request;
    for(const el of dialog.querySelectorAll('.unfinished-row')) el.setAttribute('aria-current', Number(el.dataset.index) === selected);
    panel.textContent = 'Counting pages…';
    try{
      const {pick,remaining,reason} = await fitSitting(b, minutes, readingPace(b));
      if(!panel.isConnected || token !== request) return;
      const estimate = remaining?.sittings && remaining.longest_page_min <= minutes
        ? remaining.sittings === 1 ? 'You could finish this book today.' : `About ${remaining.sittings} sittings at ${minutes} minutes a day.`
        : reason || 'Some pages may take a little longer.';
      const range = pick && (pick.start_page === pick.end_page ? 'p. '+pick.start_page : 'pp. '+pick.start_page+'–'+pick.end_page);
      panel.innerHTML = `<h3>${esc(displayBookMeta(b).title)}</h3><p>${esc(estimate)}</p>
        ${pick ? `<small>${esc(cleanChapterTitle(pick.title))} · ${range} · ~${pick.est_min} min</small>` : ''}
        ${paceReason(b) ? '<small>'+esc(paceReason(b))+'</small>' : ''}
        <div class="actions">${pick ? `<button id="quickRead" class="primary">${started(b)?'Continue':'Start reading'} ${icon('arrow')}</button>` : ''}
        <button id="quickPlan" class="link">Plan a read</button></div>`;
      if(pick) $('#quickRead').onclick = () => { dialog.close(); openChapter(b.id,pick.id,pick.start_page,false,pick); };
      $('#quickPlan').onclick = () => openPlanner(b,minutes);
    }catch(err){ if(token === request) panel.textContent = err.message; }
  }
  dialog.querySelectorAll('[data-window]').forEach(btn => btn.onclick = () => {
    minutes = Number(btn.dataset.window);
    for(const el of dialog.querySelectorAll('[data-window]')) el.setAttribute('aria-pressed',el === btn);
    fit();
  });
  dialog.querySelectorAll('.unfinished-row').forEach(btn => btn.onclick = () => {
    selected = Number(btn.dataset.index);
    fit();
    dialog.scrollTop = 0;
  });
  $('#ownFolder')?.addEventListener('click', openFolderDialog);
  fit();
}
