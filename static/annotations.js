// Highlights and notes live on the source text of a page. Offsets count Unicode
// code points, so they match Python. Painting uses CSS Highlights and leaves the text nodes alone.
(() => {
const COLORS = ['honey', 'sage', 'rose', 'sky'];
const books = new Map(); // book id -> { items, loaded, loading, queue, version, failedOn }
const greeted = new WeakSet(); // readers whose annotations have been requested
const settled = new WeakSet(); // readers already scrolled to their notebook passage
const canPaint = () => Boolean(window.CSS?.highlights && window.Highlight);
let painted = [];      // { item, range } for the text on screen
let pop = null;        // the open highlight popover
let popEl = null;
let dismissed = null;  // what the current press just closed
let mouseDown = false;
let selectionTimer;

const points = s => Array.from(s);
const here = () => state.view === 'reader' ? state.reader : null;
const byPlace = (a, b) => a.page - b.page || a.block_idx - b.block_idx || a.start_offset - b.start_offset || (a.id || 0) - (b.id || 0);
const blockOf = (r, idx) => r.pageBlocks[r.page]?.blocks?.[idx];
const translated = () => state.readLang !== 'en-IN';
const lastColor = () => COLORS.includes(localValue('noteColor', '')) ? localValue('noteColor', '') : 'honey';
const count = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/* ---------- Saved annotations. Writes for a book run one at a time. ---------- */
function entryFor(bookId){
  if(!books.has(bookId)) books.set(bookId, { bookId, items: [], loaded: false, loading: null, queue: Promise.resolve(), version: 0 });
  return books.get(bookId);
}
const urlFor = (entry, id) => `/api/books/${encodeURIComponent(entry.bookId)}/annotations${id ? '/' + id : ''}`;
const send = (method, url, body) => api(url, {
  method, keepalive: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

function enqueue(entry, task){
  entry.version++;
  const run = entry.queue.then(task);
  entry.queue = run.catch(() => {});
  return run;
}

function load(entry){
  return entry.loading ||= (async () => {
    try{
      let version, data;
      // A write made while the list was in flight makes that list stale.
      do{
        await entry.queue;
        version = entry.version;
        data = await api(urlFor(entry));
      } while(version !== entry.version);
      const known = new Map(entry.items.map(a => [a.id, a]));
      entry.items = data.annotations.map(a => {
        const saved = { note: a.note || '', color: a.color };
        return Object.assign(known.get(a.id) || {}, a, saved, { saved });
      });
      entry.loaded = true;
    } finally { entry.loading = null; }
    changed(entry);
  })();
}

function create(entry, anchor, color, note = ''){
  const item = { ...anchor, id: null, color, note };
  entry.items.push(item);
  changed(entry);
  const done = enqueue(entry, async () => {
    try{
      const res = await send('POST', urlFor(entry), { ...anchor, color, note });
      item.id = res.id;
      item.created_at = res.created_at;
      item.saved = { color, note };
    } catch(err){
      entry.items = entry.items.filter(a => a !== item);
      changed(entry);
      throw new Error('Couldn’t save your highlight. ' + err.message);
    }
  });
  return { item, done };
}

function update(entry, item, patch){
  Object.assign(item, patch);
  changed(entry);
  return enqueue(entry, async () => {
    if(!item.id) throw new Error('This highlight wasn’t saved.');
    const next = { note: item.note, color: item.color };
    if(next.note === item.saved.note && next.color === item.saved.color) return;
    try{
      await send('PUT', urlFor(entry, item.id), next);
      item.saved = next;
    } catch(err){
      // Leave a newer change in place. It is queued behind this one.
      if(item.note === next.note && item.color === next.color) Object.assign(item, item.saved);
      changed(entry);
      load(entry).catch(() => {});
      throw new Error('Couldn’t save that change. ' + err.message);
    }
  });
}

function remove(entry, item){
  entry.items = entry.items.filter(a => a !== item);
  changed(entry);
  return enqueue(entry, async () => {
    if(!item.id) return;
    try{ await api(urlFor(entry, item.id), { method: 'DELETE', keepalive: true }); }
    catch(err){
      entry.items.push(item);
      changed(entry);
      load(entry).catch(() => {});
      throw new Error('Couldn’t remove that highlight. ' + err.message);
    }
  });
}

const anchorOf = item => ({
  chapter_id: item.chapter_id, page: item.page, block_idx: item.block_idx,
  start_offset: item.start_offset, end_offset: item.end_offset, quote: item.quote,
});

function changed(entry){
  const r = here();
  if(r?.book.id !== entry.bookId) return;
  paint(r);
  passageControls(r);
}

/* ---------- Anchors: page text to code points, and back ---------- */
function wholeBlock(r, idx){
  const text = blockOf(r, idx).text;
  return { chapter_id: r.chapter.id, page: r.page, block_idx: idx, start_offset: 0, end_offset: points(text).length, quote: text };
}

// The saved span, or the only other place the same words occur. Never a guess.
function locate(item, text){
  if(points(text).slice(item.start_offset, item.end_offset).join('') === item.quote) return [item.start_offset, item.end_offset];
  const at = text.indexOf(item.quote);
  if(!item.quote || at < 0 || text.indexOf(item.quote, at + 1) >= 0) return null;
  const start = points(text.slice(0, at)).length;
  return [start, start + points(item.quote).length];
}

function rangeIn(el, text, [start, end]){
  let from = points(text).slice(0, start).join('').length;
  let to = from + points(text).slice(start, end).join('').length;
  const range = document.createRange();
  const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  let open = false;
  while(walk.nextNode()){
    const node = walk.currentNode;
    if(!open && from < node.length){ range.setStart(node, from); open = true; }
    if(open && to <= node.length){ range.setEnd(node, to); return range; }
    from -= node.length;
    to -= node.length;
  }
  return null;
}

function wholeRange(el){
  const range = document.createRange();
  range.selectNodeContents(el);
  return range;
}

// One anchor per paragraph touched by the selection. A translation keeps its whole source paragraph.
function anchorsFrom(range, r){
  const anchors = [];
  document.querySelectorAll('.prose [data-clean-bidx]').forEach(el => {
    if(!range.intersectsNode(el)) return;
    const idx = Number(el.dataset.cleanBidx), text = blockOf(r, idx)?.text;
    if(!text) return;
    const part = wholeRange(el);
    if(range.compareBoundaryPoints(Range.START_TO_START, part) > 0) part.setStart(range.startContainer, range.startOffset);
    if(range.compareBoundaryPoints(Range.END_TO_END, part) < 0) part.setEnd(range.endContainer, range.endOffset);
    const raw = part.toString();
    if(!raw.trim()) return;
    if(translated()){ anchors.push(wholeBlock(r, idx)); return; }
    const before = wholeRange(el);
    before.setEnd(part.startContainer, part.startOffset);
    const start = points(before.toString()).length + points(raw.match(/^\s*/)[0]).length;
    const quote = raw.trim(), end = start + points(quote).length;
    if(points(text).slice(start, end).join('') !== quote) return;
    anchors.push({ chapter_id: r.chapter.id, page: r.page, block_idx: idx, start_offset: start, end_offset: end, quote });
  });
  return anchors;
}

const sameAnchor = (a, b) => a.page === b.page && a.block_idx === b.block_idx && a.start_offset === b.start_offset && a.end_offset === b.end_offset;

/* ---------- Painting ---------- */
function paint(r){
  painted = [];
  const names = [...COLORS, 'source', 'draft'].map(n => 'folio-' + n);
  if(canPaint()) names.forEach(n => CSS.highlights.delete(n));
  document.querySelectorAll('.folio-mark').forEach(el => el.remove());
  const items = (books.get(r.book.id)?.items || []).filter(a => a.page === r.page).sort(byPlace);
  const groups = {};
  const describe = (el, marks) => {
    if(!marks.length) el.removeAttribute('aria-description');
    else el.setAttribute('aria-description', marks.some(a => a.note) ? 'Highlighted, with a note' : 'Highlighted');
  };

  document.querySelectorAll('.prose [data-clean-bidx]').forEach(el => {
    const idx = Number(el.dataset.cleanBidx), text = blockOf(r, idx)?.text || '';
    const marks = [];
    for(const item of items.filter(a => a.block_idx === idx)){
      const span = locate(item, text);
      if(!span) continue;
      const whole = span[0] === 0 && span[1] === points(text).length;
      const range = translated() ? wholeRange(el) : rangeIn(el, text, span);
      if(!range) continue;
      marks.push(item);
      painted.push({ item, range });
      // Part of a sentence has no exact twin in the translation, so underline the paragraph it came from.
      (groups[translated() && !whole ? 'source' : item.color] ||= []).push(range);
    }
    el.classList.toggle('has-note', marks.some(a => a.note));
    if(!canPaint()) el.dataset.folioColor = marks.at(-1)?.color || '';
    describe(el, marks);
    if(pop?.editing && !pop.items.length && pop.reader === r && pop.page === r.page){
      for(const a of pop.anchors.filter(a => a.block_idx === idx)){
        const range = translated() ? wholeRange(el) : rangeIn(el, text, [a.start_offset, a.end_offset]);
        if(range) (groups.draft ||= []).push(range);
      }
    }
  });
  if(canPaint()) for(const [name, ranges] of Object.entries(groups)){
    const layer = new Highlight(...ranges);
    layer.priority = name === 'draft' ? -1 : -2; // read-aloud highlights stay on top
    CSS.highlights.set('folio-' + name, layer);
  }

  const sheet = document.querySelector('.reading .page');
  if(!sheet) return;
  const focusIdx = r.selectedBlockIdx ?? (r.source?.page === r.page ? r.source.block_idx : null);
  sheet.querySelectorAll('.para-hit').forEach(hit => {
    const idx = Number(hit.dataset.blockIdx), b = blockOf(r, idx);
    const marks = items.filter(a => a.block_idx === idx && b && locate(a, b.text));
    describe(hit, marks);
    if(!marks.length) return;
    const top = marks.find(a => a.id && a.id === r.source?.annotation) || marks.find(a => a.quote === b.text) || marks.at(-1);
    const el = document.createElement('i');
    el.className = 'folio-mark';
    el.dataset.color = top.color;
    el.classList.toggle('partial', !marks.some(a => a.quote === b.text));
    el.classList.toggle('has-note', marks.some(a => a.note));
    el.classList.toggle('focus', idx === focusIdx);
    el.style.cssText = `left:${b.x}%;top:${b.y}%;width:${b.w}%;height:${b.h}%`;
    sheet.insertBefore(el, sheet.querySelector('.para-hit'));
    if(idx === focusIdx) sheet.querySelector('.reader-hl')?.classList.add('folio-quiet');
  });
}

function hitTest(x, y){
  return painted
    .filter(p => [...p.range.getClientRects()].some(b => x >= b.left && x <= b.right && y >= b.top && y <= b.bottom))
    .sort((a, b) => a.item.quote.length - b.item.quote.length)[0];
}

/* ---------- Shared controls ---------- */
const swatches = pressed => `<span class="folio-swatches" role="group" aria-label="Highlight colour">${COLORS.map(c =>
  `<button type="button" data-color="${c}" data-key="${c}" aria-label="${c[0].toUpperCase() + c.slice(1)} highlight" title="${c[0].toUpperCase() + c.slice(1)}" aria-pressed="${pressed === c}"></button>`).join('')}</span>`;
const quoted = s => `“${esc(s)}”`;

/* ---------- Beside “Keep this passage” ---------- */
function passageControls(r){
  const idx = r.selectedBlockIdx, block = blockOf(r, idx);
  if(!block) return;
  const entry = entryFor(r.book.id);
  const marks = entry.items.filter(a => a.page === r.page && a.block_idx === idx && locate(a, block.text)).sort(byPlace);
  const whole = marks.find(a => a.quote === block.text);
  const parts = marks.filter(a => a !== whole);
  document.querySelectorAll('[data-bookmark]').forEach(btn => {
    let box = btn.nextElementSibling;
    if(!box?.matches('.folio-passage')){
      box = document.createElement('div');
      box.className = 'folio-passage';
      box.setAttribute('aria-live', 'off');
      btn.after(box);
    }
    const focus = box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    box.innerHTML = `<div class="folio-row">${swatches(whole?.color)}
        <button type="button" class="link" data-key="note">${icon('quill')}${whole?.note ? 'Edit note' : 'Add note'}</button>
        ${whole ? '<button type="button" class="link" data-key="remove">Remove</button>' : ''}</div>
      ${whole?.note ? `<p class="folio-note-text">${esc(whole.note)}</p>` : ''}
      ${parts.map((a, i) => `<button type="button" class="folio-part" data-key="part${i}"><q data-color="${a.color}">${esc(a.quote)}</q>${a.note ? `<small>${esc(a.note)}</small>` : ''}</button>`).join('')}`;
    box.querySelectorAll('[data-color]:not(q)').forEach(b => b.onclick = () => {
      keepLocal('noteColor', b.dataset.color);
      const done = whole ? update(entry, whole, { color: b.dataset.color }) : create(entry, wholeBlock(r, idx), b.dataset.color).done;
      done.catch(err => toast(err.message));
    });
    box.querySelector('[data-key=note]').onclick = e => openPop(r, {
      items: whole ? [whole] : [], anchors: whole ? [] : [wholeBlock(r, idx)], editing: true,
    }, e.currentTarget.getBoundingClientRect(), e.currentTarget);
    const drop = box.querySelector('[data-key=remove]');
    if(drop) drop.onclick = () => removeWithUndo(r, [whole], drop.getBoundingClientRect());
    box.querySelectorAll('.folio-part').forEach((b, i) => {
      b.onclick = () => openPop(r, { items: [parts[i]], anchors: [] }, b.getBoundingClientRect(), b);
    });
    if(focus) (box.querySelector(`[data-key="${focus}"]`) || box.querySelector('[data-key=note]')).focus({ preventScroll: true });
  });
}

/* ---------- Popover on desktop, sheet on a phone ---------- */
function openPop(r, { items, anchors, editing = false, removed = null }, rect, opener = null){
  clearTimeout(pop?.timer);
  if(!popEl){
    popEl = document.createElement('div');
    popEl.id = 'folioPop';
    popEl.setAttribute('role', 'dialog');
    popEl.addEventListener('mousedown', e => { if(!e.target.closest('textarea')) e.preventDefault(); });
    popEl.addEventListener('keydown', e => {
      if(e.key.startsWith('Arrow')) e.stopPropagation(); // arrows turn pages elsewhere
      if(e.key === 'Enter' && (e.metaKey || e.ctrlKey) && pop?.editing){ e.preventDefault(); saveNote(pop); }
    });
    document.body.append(popEl);
  }
  pop = {
    reader: r, page: r.page, entry: entryFor(r.book.id), items, anchors, editing, removed, opener, busy: false, error: '',
    color: items[0]?.color || lastColor(), draft: items[0]?.note || '',
    source: translated() && r.clean,
    rect: { left: rect.left + scrollX, right: rect.right + scrollX, top: rect.top + scrollY, bottom: rect.bottom + scrollY },
  };
  renderPop();
  if(editing) paint(r);
}

function closePop(restoreFocus = false){
  if(!pop) return;
  const old = pop;
  const hadFocus = popEl.contains(document.activeElement);
  clearTimeout(old.timer);
  pop = null;
  popEl.hidden = true;
  popEl.innerHTML = '';
  const r = here();
  if(r) paint(r);
  if(restoreFocus && hadFocus){
    const idx = (old.items[0] || old.anchors[0])?.block_idx;
    const back = old.opener?.isConnected ? old.opener :
      [...document.querySelectorAll('.folio-passage [data-key=note]')].find(el => el.offsetParent) ||
      document.querySelector(`[data-clean-bidx="${idx}"],[data-block-idx="${idx}"]`);
    back?.focus({ preventScroll: true });
  }
}

const isDirty = () => Boolean(pop?.editing && pop.draft.trim() !== (pop.items[0]?.saved?.note || pop.items[0]?.note || ''));

function renderPop(){
  const p = pop, item = p.items[0], hadFocus = popEl.contains(document.activeElement);
  const quote = item?.quote || p.anchors[0]?.quote || '';
  const total = p.items.length + p.anchors.length;
  popEl.hidden = false;
  popEl.dataset.theme = localValue('theme', 'paper');
  popEl.className = p.editing ? 'editing' : '';
  popEl.setAttribute('aria-label', p.editing ? 'Note on this passage' : 'Highlight');
  if(p.removed){
    popEl.innerHTML = `<div class="folio-row"><span role="status">${p.removed.length === 1 ? 'Highlight removed' : count(p.removed.length, 'highlight') + ' removed'}</span><button type="button" class="link" data-act="undo">Undo</button></div>`;
  } else if(!total){
    popEl.innerHTML = `<p class="folio-hint" role="status">${blockOf(p.reader, 0) ? 'Select words inside a paragraph to highlight them.' : 'This page has no source text to attach a highlight to.'}</p>`;
  } else {
    popEl.innerHTML = `
      ${p.editing || p.source ? `<p class="folio-context">${p.source ? 'Saved on the original paragraph: ' : ''}${quoted(quote)}${total > 1 ? ` and ${count(total - 1, 'more paragraph')}` : ''}</p>` : ''}
      ${!p.editing && item?.note ? `<p class="folio-note-text">${esc(item.note)}</p>` : ''}
      ${p.editing ? `<textarea rows="4" maxlength="4000" aria-label="Your note" placeholder="What do you want to remember?">${esc(p.draft)}</textarea>` : ''}
      <p class="folio-error" role="alert">${esc(p.error)}</p>
      <div class="folio-row">${swatches(item || p.editing ? p.color : '')}
        ${p.editing
          ? `<span class="folio-end"><button type="button" class="link" data-act="cancel">Cancel</button><button type="button" class="primary" data-act="save" ${p.busy ? 'disabled' : ''}>${p.busy ? 'Saving…' : 'Save note'}</button></span>`
          : `<button type="button" class="link" data-act="note">${icon('quill')}${item?.note ? 'Edit note' : 'Add note'}</button>
             ${item && p.reader.selectedBlockIdx !== item.block_idx ? '<button type="button" class="link" data-act="look">Closer look</button>' : ''}
             ${item ? '<button type="button" class="link" data-act="remove">Remove</button>' : ''}
             <button type="button" class="icon folio-close" data-act="close" aria-label="Close">${icon('x')}</button>`}
      </div>`;
  }
  const act = (name, fn) => { const b = popEl.querySelector(`[data-act=${name}]`); if(b) b.onclick = fn; };
  popEl.querySelectorAll('[data-color]').forEach(b => b.onclick = () => pickColor(b.dataset.color));
  act('note', () => { p.editing = true; renderPop(); paint(p.reader); });
  act('cancel', () => {
    if(!p.items.length || p.opener){ closePop(true); return; }
    p.editing = false; p.error = ''; p.draft = item.note;
    renderPop();
  });
  act('save', () => saveNote(p));
  act('close', () => { getSelection().removeAllRanges(); closePop(true); });
  act('look', () => { const text = blockOf(p.reader, item.block_idx)?.text; closePop(); unfoldParagraph(item.block_idx, text); });
  act('remove', () => removeWithUndo(p.reader, p.items, null));
  act('undo', () => {
    const back = p.removed.map(a => create(p.entry, anchorOf(a), a.color, a.note).done);
    closePop(true);
    Promise.all(back).catch(err => toast(err.message));
  });
  const box = popEl.querySelector('textarea');
  if(box){
    box.oninput = () => { p.draft = box.value; };
    box.focus({ preventScroll: true });
    box.setSelectionRange(box.value.length, box.value.length);
  } else if(hadFocus) popEl.querySelector('button')?.focus({ preventScroll: true });
  placePop();
}

function placePop(){
  if(!pop) return;
  popEl.style.cssText = '';
  if(matchMedia('(max-width:680px)').matches){
    const view = window.visualViewport; // keep the sheet above the phone keyboard
    popEl.style.bottom = Math.max(0, innerHeight - view.height - view.offsetTop) + 'px';
    return;
  }
  const { left, right, top, bottom } = pop.rect;
  const w = popEl.offsetWidth, h = popEl.offsetHeight;
  const x = Math.max(12, Math.min(innerWidth - w - 28, (left + right) / 2 - scrollX - w / 2));
  const above = top - scrollY - h - 10, below = bottom - scrollY + 12;
  // A tablet puts its own selection menu above the text.
  const y = above >= 78 && !matchMedia('(pointer:coarse)').matches ? above : Math.min(below, innerHeight - h - 12);
  popEl.style.left = x + scrollX + 'px';
  popEl.style.top = Math.max(12, y) + scrollY + 'px';
}

function pickColor(color){
  const p = pop;
  keepLocal('noteColor', color);
  p.color = color;
  let jobs;
  if(p.items.length) jobs = p.items.map(a => update(p.entry, a, { color }));
  else if(!p.editing){
    const made = p.anchors.map(a => create(p.entry, a, color));
    p.items = made.map(m => m.item);
    p.anchors = [];
    jobs = made.map(m => m.done);
    getSelection().removeAllRanges();
  }
  renderPop();
  popEl.querySelector(`.folio-swatches [data-color=${color}]`)?.focus({ preventScroll: true });
  if(jobs) Promise.all(jobs).catch(err => {
    toast(err.message);
    if(pop !== p) return;
    p.items = p.items.filter(a => p.entry.items.includes(a));
    if(!p.items.length && !isDirty()) closePop();
    else { p.color = p.items[0]?.color || color; if(!p.editing) renderPop(); }
  });
}

// The first paragraph carries the note. A failed save keeps the draft on screen.
async function saveNote(p){
  if(p.busy) return;
  const note = p.draft.trim();
  p.busy = true;
  p.error = '';
  const save = popEl.querySelector('[data-act=save]');
  if(save){ save.disabled = true; save.textContent = 'Saving…'; }
  try{
    // A highlight whose first save failed has to be made again.
    const lost = p.items.filter(a => !p.entry.items.includes(a));
    p.items = p.items.filter(a => p.entry.items.includes(a));
    p.anchors.unshift(...lost.map(anchorOf));
    if(p.items.length) await update(p.entry, p.items[0], { note });
    while(p.anchors.length){
      const { item, done } = create(p.entry, p.anchors[0], p.color, p.items.length ? '' : note);
      await done;
      p.items.push(item);
      p.anchors.shift();
    }
    p.busy = false;
    if(pop !== p) return;
    getSelection().removeAllRanges();
    closePop(true);
  } catch(err){
    p.busy = false;
    p.error = err.message;
    if(pop === p) renderPop();
    else toast(err.message);
  }
}

function removeWithUndo(r, items, rect){
  const entry = entryFor(r.book.id);
  const gone = items.map(a => ({ ...a }));
  const at = rect || { left: pop.rect.left - scrollX, right: pop.rect.right - scrollX, top: pop.rect.top - scrollY, bottom: pop.rect.bottom - scrollY };
  const hadFocus = popEl?.contains(document.activeElement);
  const jobs = items.map(a => remove(entry, a));
  openPop(r, { items: [], anchors: [], removed: gone }, at);
  if(hadFocus) popEl.querySelector('[data-act=undo]').focus({ preventScroll: true });
  const p = pop;
  p.timer = setTimeout(() => { if(pop === p) closePop(true); }, 7000);
  Promise.all(jobs).catch(err => { if(pop === p) closePop(); toast(err.message); });
}

/* ---------- Selecting text ---------- */
function proseSelection(){
  const sel = getSelection();
  if(!sel.rangeCount || sel.isCollapsed || !sel.toString().trim()) return null;
  const range = sel.getRangeAt(0);
  const root = document.querySelector('.reading .prose');
  return root && range.intersectsNode(root) && (root.contains(range.startContainer) || root.contains(range.endContainer)) ? range : null;
}

function readSelection(){
  const r = here();
  if(!r?.clean || dialog.open || mouseDown || isDirty() || pop?.busy) return;
  const range = proseSelection();
  if(!range || !r.pageBlocks[r.page]) return;
  const anchors = anchorsFrom(range, r);
  if(pop && !pop.removed && anchors.length && pop.anchors.length === anchors.length && anchors.every((a, i) => sameAnchor(a, pop.anchors[i]))) return;
  const existing = anchors.length === 1 && entryFor(r.book.id).items.find(a => sameAnchor(a, anchors[0]));
  openPop(r, existing ? { items: [existing], anchors: [] } : { items: [], anchors }, range.getBoundingClientRect());
}

document.addEventListener('selectionchange', () => {
  clearTimeout(selectionTimer);
  selectionTimer = setTimeout(readSelection, 220);
});

document.addEventListener('pointerdown', e => {
  dismissed = null;
  mouseDown = e.pointerType === 'mouse' && e.button === 0;
  if(!pop || e.pointerType !== 'mouse' || dialog.open || popEl.contains(e.target) || isDirty() || pop.busy) return;
  dismissed = pop;
  closePop();
}, true);

for(const type of ['pointerup', 'pointercancel']) document.addEventListener(type, () => {
  if(!mouseDown) return;
  mouseDown = false;
  clearTimeout(selectionTimer);
  selectionTimer = setTimeout(readSelection, 20);
}, true);

document.addEventListener('click', e => {
  const r = here();
  if(!r || dialog.open || popEl?.contains(e.target)) return;
  if(proseSelection()) return;
  // Touch closes on a tap rather than on the start of a scroll.
  if(pop && !dismissed && !isDirty() && !pop.busy && e.detail){ dismissed = pop; closePop(); }
  const was = dismissed;
  dismissed = null;
  const surface = e.target.closest?.('.reading .prose,.reading .page');
  if(!surface || !e.detail) return;
  const hit = !isDirty() && surface.matches('.prose') && hitTest(e.clientX, e.clientY);
  if(!hit && !was) return;
  e.preventDefault();
  e.stopPropagation();
  if(hit && !was?.items.includes(hit.item)) openPop(r, { items: [hit.item], anchors: [] }, hit.range.getBoundingClientRect());
}, true);

document.addEventListener('keydown', e => {
  if(!pop || dialog.open) return;
  if(e.key === 'Escape'){
    e.preventDefault();
    e.stopPropagation();
    const cancel = popEl.querySelector('[data-act=cancel]');
    if(cancel) cancel.click();
    else { getSelection().removeAllRanges(); closePop(true); }
  } else if(e.key === 'Tab' && !e.shiftKey && !popEl.contains(document.activeElement)){
    const first = popEl.querySelector('button');
    if(first){ e.preventDefault(); first.focus({ preventScroll: true }); }
  }
}, true);

window.addEventListener('resize', placePop);
window.visualViewport?.addEventListener('resize', placePop);
window.visualViewport?.addEventListener('scroll', () => { if(matchMedia('(max-width:680px)').matches) placePop(); });

// Turning the page or leaving the book saves a note in progress.
function leavePage(){
  if(!pop) return;
  if(isDirty()) saveNote(pop);
  else if(!pop.busy) closePop();
}
const viewWatch = new MutationObserver(() => { if(!here()) leavePage(); });
let watching = false;

/* ---------- Reader hook, called after every render ---------- */
function wireAnnotations(r){
  if(!r) return;
  if(!watching){ viewWatch.observe(app, { childList: true }); watching = true; }
  if(pop && (pop.reader !== r || pop.page !== r.page)) leavePage();
  const entry = entryFor(r.book.id);
  if(!greeted.has(r) || (!entry.loaded && !entry.loading && entry.failedOn !== r.page)){
    greeted.add(r);
    load(entry).catch(err => { entry.failedOn = r.page; toast('Couldn’t load your highlights. ' + err.message); });
  }
  paint(r);
  passageControls(r);
  if(r.source?.annotation){
    const label = document.querySelector('.reader-caption span');
    if(label) label.textContent = 'From your notebook';
    showSource(r);
  }
}

function showSource(r){
  if(settled.has(r) || state.reader !== r || r.page !== r.source.page) return;
  const img = document.querySelector('.reading .page-sheet');
  if(img && !img.complete){ img.addEventListener('load', () => showSource(r), { once: true }); return; }
  const el = document.querySelector(`.reading [data-block-idx="${r.source.block_idx}"],.reading [data-clean-bidx="${r.source.block_idx}"]`);
  if(!el) return;
  settled.add(r);
  const box = el.getBoundingClientRect();
  if(!scrollY && box.bottom > innerHeight - 60) el.scrollIntoView({ block: 'center' });
}

/* ---------- Notebook ---------- */
async function openNotebook(book){
  const entry = entryFor(book.id);
  showDialog('Your notebook', '<section class="folio-notebook"><p role="status">Opening your notes…</p></section>');
  const panel = dialog.querySelector('.folio-notebook');
  try{
    const [detail] = await Promise.all([book.chapters ? book : api('/api/books/' + encodeURIComponent(book.id)), load(entry)]);
    if(panel.isConnected && dialog.open) fillNotebook(panel, detail, entry);
  } catch(err){
    if(!panel.isConnected) return;
    panel.innerHTML = `<p role="alert">Couldn’t open your notes. ${esc(err.message)}</p><button type="button" class="link">Try again</button>`;
    panel.querySelector('button').onclick = () => openNotebook(book);
  }
}

function fillNotebook(panel, book, entry){
  const items = [...entry.items].sort(byPlace);
  const shelfBook = state.lib.books.find(b => b.id === book.id) || book;
  const drafts = new Map(); // item -> open textarea
  const holds = (c, page) => page >= c.start_page && page <= c.end_page;
  const chapterOf = a => {
    const own = book.chapters.find(c => c.id === a.chapter_id);
    return own && holds(own, a.page) ? own : book.chapters.find(c => holds(c, a.page));
  };
  let filter = 'all';
  panel.innerHTML = `
    <header>
      ${shelfBook.cover_url ? `<img src="${esc(shelfBook.cover_url)}" alt="">` : ''}
      <div><h3>${esc(displayBookMeta(book).title)}</h3><p class="folio-count" role="status"></p></div>
    </header>
    <p class="folio-empty" hidden>Select a line in clean text, or tap a paragraph on the page. The words you highlight and the notes you write will be here.</p>
    <div class="folio-tools">
      <div class="folio-filters" role="group" aria-label="Show"></div>
      <div class="folio-downloads"><span>Personal edition</span><button type="button" class="link" data-edition="pdf">PDF</button><button type="button" class="link" data-edition="md">Markdown</button></div>
    </div>
    <p class="folio-error" role="alert"></p>
    <div class="folio-list"></div>
    ${state.publicMode ? '<p class="folio-temp">The demo keeps your notes for seven days. Download an edition to keep them for good.</p>' : ''}`;
  const error = panel.querySelector(':scope > .folio-error'), list = panel.querySelector('.folio-list');
  const fail = err => { if(panel.isConnected && dialog.open) error.textContent = err.message; else toast(err.message); };

  function refresh(){
    const live = entry.items, notes = live.filter(a => a.note).length;
    const used = COLORS.filter(c => live.some(a => a.color === c));
    if(filter !== 'all' && filter !== 'notes' && !used.includes(filter)) filter = 'all';
    if(filter === 'notes' && !notes) filter = 'all';
    panel.querySelector('.folio-count').textContent = live.length ? count(live.length, 'highlight') + (notes ? ' · ' + count(notes, 'note') : '') : 'No highlights yet';
    panel.querySelector('.folio-empty').hidden = Boolean(live.length || list.querySelector('.folio-entry'));
    panel.querySelector('.folio-filters').hidden = !live.length;
    const bar = panel.querySelector('.folio-filters');
    const focus = bar.contains(document.activeElement);
    bar.innerHTML = `<button type="button" data-filter="all" aria-pressed="${filter === 'all'}">All</button>
      ${notes ? `<button type="button" data-filter="notes" aria-pressed="${filter === 'notes'}">With notes</button>` : ''}
      ${used.length > 1 ? used.map(c => `<button type="button" data-filter="${c}" data-color="${c}" aria-label="${c[0].toUpperCase() + c.slice(1)} highlights" aria-pressed="${filter === c}"></button>`).join('') : ''}`;
    bar.querySelectorAll('button').forEach(b => b.onclick = () => { filter = b.dataset.filter; refresh(); });
    if(focus) bar.querySelector('[aria-pressed=true]').focus();
    list.querySelectorAll('.folio-entry').forEach(row => {
      const a = row.item;
      row.hidden = !(filter === 'all' || drafts.has(a) || (filter === 'notes' ? a.note : a.color === filter));
    });
    list.querySelectorAll('.folio-chapter').forEach(g => { g.hidden = !g.querySelector('.folio-entry:not([hidden])'); });
  }

  function drawRow(row, focus){
    const a = row.item, ch = chapterOf(a), editing = drafts.has(a);
    row.dataset.color = a.color;
    row.innerHTML = `
      <blockquote class="${a.quote.length > 420 ? 'long' : ''}"><mark>${esc(a.quote)}</mark></blockquote>
      ${a.quote.length > 420 ? '<button type="button" class="link folio-more" data-act="more" aria-expanded="false">Show full passage</button>' : ''}
      ${editing ? `<textarea rows="4" maxlength="4000" aria-label="Your note" placeholder="What do you want to remember?">${esc(a.note)}</textarea>
          <div class="folio-row">${swatches(a.color)}<span class="folio-end"><button type="button" class="link" data-act="cancel">Cancel</button><button type="button" class="primary" data-act="save">Save</button></span></div>`
        : `${a.note ? `<p class="folio-note-text">${esc(a.note)}</p>` : ''}
          <div class="folio-row">
            ${ch ? `<button type="button" class="link folio-jump" data-act="jump" aria-label="Go to page ${a.page}">Page ${a.page} ${icon('arrow')}</button>` : `<span>Page ${a.page}</span>`}
            <span class="folio-end"><button type="button" class="link" data-act="edit">${a.note ? 'Edit' : 'Add note'}</button><button type="button" class="link" data-act="remove">Remove</button></span>
          </div>`}`;
    const act = (name, fn) => { const b = row.querySelector(`[data-act=${name}]`); if(b) b.onclick = fn; };
    act('more', e => {
      const open = row.querySelector('blockquote').classList.toggle('long');
      e.currentTarget.textContent = open ? 'Show full passage' : 'Show less';
      e.currentTarget.setAttribute('aria-expanded', !open);
    });
    act('jump', () => {
      dialog.close();
      openChapter(book.id, ch.id, a.page, false, null, { annotation: a.id, chapter_id: ch.id, page: a.page, block_idx: a.block_idx, passage: a.quote });
    });
    act('edit', () => { drafts.set(a, null); drawRow(row); });
    act('remove', () => {
      const old = { ...a }, next = row.nextElementSibling;
      drafts.delete(a);
      const gone = remove(entry, a);
      row.innerHTML = '<div class="folio-row"><span role="status">Highlight removed</span><button type="button" class="link">Undo</button></div>';
      const undo = row.querySelector('button');
      undo.focus();
      undo.onclick = () => {
        const made = create(entry, anchorOf(old), old.color, old.note);
        row.item = made.item;
        drawRow(row, 'remove');
        refresh();
        made.done.catch(err => { row.remove(); refresh(); fail(err); });
      };
      refresh();
      row.hidden = false;
      row.parentElement.hidden = false;
      gone.catch(err => { row.item = a; drawRow(row); refresh(); fail(err); });
    });
    const box = row.querySelector('textarea');
    if(box){
      drafts.set(a, box);
      const finish = () => { drafts.delete(a); drawRow(row, 'edit'); refresh(); };
      const save = async () => {
        const btn = row.querySelector('[data-act=save]');
        if(btn.disabled) return;
        btn.disabled = true;
        error.textContent = '';
        try{ await update(entry, a, { note: box.value.trim() }); if(drafts.get(a) === box) finish(); }
        catch(err){ btn.disabled = false; fail(err); }
      };
      act('save', save);
      act('cancel', finish);
      row.querySelectorAll('.folio-swatches button').forEach(b => b.onclick = () => {
        const show = () => {
          row.dataset.color = a.color;
          row.querySelectorAll('.folio-swatches button').forEach(x => x.setAttribute('aria-pressed', x.dataset.color === a.color));
        };
        const job = update(entry, a, { color: b.dataset.color });
        show(); refresh();
        job.catch(err => { show(); refresh(); fail(err); });
      });
      box.onkeydown = e => {
        if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); finish(); }
        if(e.key === 'Enter' && (e.metaKey || e.ctrlKey)){ e.preventDefault(); save(); }
      };
      box.focus();
      box.setSelectionRange(box.value.length, box.value.length);
    } else if(focus) row.querySelector(`[data-act=${focus}]`)?.focus();
  }

  const groups = new Map();
  for(const a of items){
    const ch = chapterOf(a), key = ch?.id || '';
    if(!groups.has(key)){
      const group = document.createElement('section');
      group.className = 'folio-chapter';
      group.innerHTML = `<h4>${esc(ch ? cleanChapterTitle(ch.title) : 'Other pages')}</h4>`;
      groups.set(key, group);
      list.append(group);
    }
    const row = document.createElement('article');
    row.className = 'folio-entry';
    row.item = a;
    drawRow(row);
    groups.get(key).append(row);
  }
  refresh();

  panel.querySelectorAll('[data-edition]').forEach(btn => btn.onclick = async () => {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Preparing…';
    error.textContent = '';
    try{ await downloadEdition(book, entry, btn.dataset.edition); }
    catch(err){ fail(new Error('Couldn’t prepare your download. ' + err.message)); }
    btn.disabled = false;
    btn.textContent = label;
  });

  // Closing the notebook keeps a note you were still writing.
  dialog.addEventListener('close', () => {
    for(const [a, box] of drafts) if(box && box.value.trim() !== a.note) update(entry, a, { note: box.value.trim() }).catch(err => toast(err.message));
    drafts.clear();
  }, { once: true });
}

async function downloadEdition(book, entry, type){
  await entry.queue; // include the highlight you just made
  const res = await fetch(`/api/books/${encodeURIComponent(book.id)}/edition.${type}`);
  if(!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `Request failed (${res.status})`);
  const head = res.headers.get('Content-Disposition') || '';
  const star = head.match(/filename\*=UTF-8''([^;]+)/i)?.[1], plain = head.match(/filename="?([^";]+)"?/i)?.[1];
  const slug = displayBookMeta(book).title.toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '-').replace(/^-|-$/g, '') || 'book';
  const a = document.createElement('a');
  a.href = URL.createObjectURL(await res.blob());
  a.download = star ? decodeURIComponent(star) : plain || `${slug}-notes.${type}`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

window.wireAnnotations = wireAnnotations;
window.openNotebook = openNotebook;
})();
