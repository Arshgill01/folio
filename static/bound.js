// Folio is bound in the cloth of the book being read.
// Three signals, one meaning each: cloth is which book, leaves are how much, marigold is your place.
const cloths = {}; // book id -> colour taken from its cover

function clothFrom(img){
  const canvas = document.createElement('canvas'), c = canvas.getContext('2d', {willReadFrequently:true});
  canvas.width = 24; canvas.height = 34;
  c.drawImage(img, 0, 0, 24, 34);
  const px = c.getImageData(0, 0, 24, 34).data, hues = {};
  for(let i = 0; i < px.length; i += 4){
    const [r,g,b] = [px[i], px[i+1], px[i+2]], hi = Math.max(r,g,b), d = hi - Math.min(r,g,b);
    if(hi < 25 || d / hi < .3) continue;
    const h = 60 * (hi === r ? ((g-b)/d + 6) % 6 : hi === g ? (b-r)/d + 2 : (r-g)/d + 4);
    const sum = hues[Math.round(h / 24) % 15] ??= {n:0, h:0, s:0, l:0};
    const l = (2*hi - d) / 510;
    sum.n++; sum.h += h; sum.l += l; sum.s += d / 255 / (1 - Math.abs(2*l - 1));
  }
  const top = Object.values(hues).sort((a,b) => b.n - a.n)[0];
  // Plain and scanned covers get a dark binder's grey.
  if(!top || top.n < 60) return 'hsl(220 9% 21%)';
  // Dark enough for white type at 7:1 whatever the hue.
  const s = Math.min(.56, Math.max(.28, top.s / top.n)), l = Math.min(.27, Math.max(.16, top.l / top.n));
  return `hsl(${Math.round(top.h / top.n)} ${Math.round(s*100)}% ${Math.round(l*100)}%)`;
}

function dress(book, el = document.documentElement){
  const id = book?.book_id || book?.id;
  if(!id) return el.style.removeProperty('--cloth');
  el.dataset.cloth = id;
  if(cloths[id]) return el.style.setProperty('--cloth', cloths[id]);
  const img = new Image();
  img.onload = () => {
    cloths[id] = clothFrom(img);
    if(el.dataset.cloth === id) el.style.setProperty('--cloth', cloths[id]);
  };
  img.src = book.cover_url;
}

// The closed book, seen with its page edges. Today's pages are the marigold ones.
function jacket(pick, pages, first, last){
  return `<span class="jacket" aria-hidden="true" style="--n:${pages || last};--a:${first - 1};--b:${last}">
    <img src="${pick.cover_url}" alt=""><i class="edge"></i></span>`;
}

// A margin note sits beside the line it belongs to, as far as the window allows.
function alignNote(){
  const note = $('.unfold-aside'), line = $('.para-hit.active,.prose-para.active');
  if(!note || !line || !note.offsetParent) return;
  const top = note.parentElement.getBoundingClientRect().top;
  const room = innerHeight - 24 - note.offsetHeight;
  note.style.marginTop = Math.max(0, Math.min(line.getBoundingClientRect().top, Math.max(room, 88)) - top - 32) + 'px';
}
