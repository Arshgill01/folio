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
    toast('Browser storage is unavailable. Changes won’t persist.');
    return false;
  }
}

// Shelf estimates are sampled at 220 wpm. The planner counts the actual pages.
function pacedMinutes(book, minutes){
  return Math.ceil(book?.needs_ocr ? minutes : minutes * 220 / localValue('wpm', 220));
}

function measurePage(r, lines){
  r.sample = null;
  if(r.review || r.chapter.completed_at || document.hidden || dialog.open) return;
  const words = lines.join(' ').trim().split(/\s+/).length;
  if(words >= 60) r.sample = {words, started:performance.now()};
}

function countPage(r){
  const sample = r.sample;
  r.sample = null;
  if(!sample || !r.clean || document.hidden || dialog.open) return;
  const seconds = (performance.now() - sample.started) / 1000;
  const speed = sample.words * 60 / seconds;
  if(seconds < 15 || seconds > 600 || speed < 80 || speed > 500) return;
  const speeds = localValue('speeds', []);
  keepLocal('speeds', [...speeds.slice(-4), Math.round(speed)]);
}

document.addEventListener('visibilitychange', () => {
  if(state.reader) state.reader.sample = null;
});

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
      const {pick} = await fitSitting(current, plan.minutes, localValue('wpm', 220));
      if(!button.isConnected) return;
      if(!pick) return openPlanner(current, plan.minutes);
      await openChapter(current.id, pick.id, pick.start_page, false, pick);
    } catch(err){ toast(err.message); }
    finally { button.disabled = false; }
  };
}

function fitSitting(book, minutes, wpm){
  return api(`/api/chapters/${book.next_chapter_id}/session?minutes=${minutes}&wpm=${wpm}`);
}

function openPlanner(book, minutes = 10){
  const speeds = localValue('speeds', []).sort((a,b) => a-b);
  const suggestion = (speeds[Math.floor((speeds.length-1)/2)] + speeds[Math.floor(speeds.length/2)]) / 2;
  const previous = localValue('plan', null);
  showDialog('Plan a read', `<section class="planner">
    <div class="plan-book"><img alt="" src="${book.cover_url}"><div>
      <small>${esc(book.title)}</small><h3 id="planChapter">Next unfinished chapter</h3>
    </div></div>
    <div class="durations" aria-label="Time available" role="group">
      ${[5,10,15,25].map(n=>`<button data-minutes="${n}" aria-pressed="${minutes===n}">${n} min</button>`).join('')}
    </div>
    <label for="pace">Reading pace <output id="paceLabel"></output></label>
    <input id="pace" type="range" min="80" max="500" step="5" value="${Number(localValue('wpm', 220))}">
    ${speeds.length >= 2 ? `<button class="link" id="usePace">Use my recent pace · ${Math.round(suggestion/5)*5} wpm</button>` :
      '<small>After two full pages in clean text, Folio can suggest a pace from your page turns.</small>'}
    <div class="estimate" role="status"><strong id="estimate"></strong>
      <div class="chapter-line"><i></i></div><small id="planDetail"></small>
      <p id="finishDate"></p>
    </div>
    <div class="actions">
      <button class="primary" id="startPlan" disabled>Read now ${icon('arrow')}</button>
      <button class="link" id="savePlan" disabled>${previous ? 'Replace saved plan' : 'Save for later'}</button>
    </div>
  </section>`);
  const slider = $('#pace'), save = $('#savePlan'), start = $('#startPlan');
  let generation = 0, pick, timer, sittings;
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
        $('.chapter-line i').style.marginLeft = 100*(first-a)/(b-a+1) + '%';
        $('.chapter-line i').style.width = 100*(last-first+1)/(b-a+1) + '%';
        $('#planDetail').textContent = last === b ? 'To the end of the chapter' : `Next time, pick up on page ${last + 1}`;
        if(result.remaining?.sittings){
          const {sittings:count, longest_page_min:longest} = result.remaining;
          const lastDay = new Date();
          lastDay.setDate(lastDay.getDate() + count);
          const when = lastDay.toLocaleDateString('en-GB',{day:'numeric', month:'long',year:lastDay.getFullYear() === new Date().getFullYear() ? undefined : 'numeric'});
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
  slider.oninput = () => refresh(100);
  if($('#usePace')) $('#usePace').onclick = () => { slider.value = suggestion; refresh(); };
  save.onclick = () => {
    if(!keepLocal('plan', {bookId:book.id, minutes, sittings})) return;
    keepLocal('wpm', Number(slider.value));
    dialog.close();
    goHome();
  };
  start.onclick = () => {
    keepLocal('wpm', Number(slider.value));
    dialog.close();
    openChapter(book.id, pick.id, pick.start_page, false, pick);
  };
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
    const start = new Date();
    start.setDate(start.getDate() + 1);
    start.setHours(h,m,0,0);
    const stamp = d => d.toISOString().replace(/[-:]/g,'').replace(/\.\d+Z$/,'Z');
    const lines = ['BEGIN:VCALENDAR','VERSION:2.0','PRODID:-//Folio//Reading//EN','BEGIN:VEVENT',
      'UID:' + start.getTime() + '@folio.local', 'DTSTAMP:' + stamp(new Date()), 'SUMMARY:Read with Folio',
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
  if(!state.rec.max_minutes) return pick.idx === 1 ? 'Start at the beginning.' : 'Chapter ' + pick.idx + ' of this book.';
  return pick.idx === 1 ? 'The whole first chapter fits.' : 'You have time for the whole chapter.';
}
