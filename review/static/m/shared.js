/* What the desktop pages (Cull, Gallery, Practice) share, as window.CB:
     details()      a drawer over the rail: camera details, Find in Lightroom, and the people in a photo
     pickPerson()   choose a named person or type a new name; assign() also does the write
     ask(), toast() a question, and a line with Undo
     paintImport()  fills [data-cb-import] and [data-cb-last-import] with what the ingest is doing
   The wording and the rules follow the iPhone app (ios/CullingBayCore: PhotoInfoFormat,
   FindInLightroomModel, PeopleFormat, ImportStatusModel). */
'use strict';
window.CB = window.cbPhone ? null : (() => {

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const plural = (n, word) => n.toLocaleString() + ' ' + word + (n === 1 ? '' : 's');
const faceImg = (id, size) => '/m/api/face/' + id + '?s=' + (size || 'small');
const facePic = (id, size) => id == null ? '<span class="cb-face" aria-hidden="true"></span>'
  : '<img class="cb-face" src="' + faceImg(id, size) + '" alt="" loading="lazy">';

/* ---------------------------------------------------------------- the server */
// A read, or with a body a write. A failure throws an Error with .status (0 when the PC didn't
// answer) and .person, the one who already has a name.
async function api(url, body, signal) {
  let r;
  try {
    r = await fetch(url, body ? { method: 'POST', body: JSON.stringify(body), signal,
      headers: { 'Content-Type': 'application/json', 'X-Culling-Bay': '1' } } : { cache: 'no-cache', signal });
  } catch (e) {
    if (e.name === 'AbortError') throw e;
    throw Object.assign(new Error('the PC can’t be reached'), { status: 0 });
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.error || 'HTTP ' + r.status), { status: r.status, person: data.person });
  return data;
}

/* ---------------------------------------------------------------- dialogs and the toast */
function dialog(cls, label) {
  const d = document.createElement('dialog');
  d.className = 'cb-dialog ' + cls;
  d.setAttribute('aria-label', label);
  d.addEventListener('close', () => d.remove());
  d.addEventListener('click', e => { if (e.target === d) d.close(); });   // the backdrop
  document.body.append(d);
  return d;
}
const CLOSE = '<button type="button" class="cb-x" data-cb="close" aria-label="Close">×</button>';

function ask(title, text, ok, danger) {   // resolves true or false
  return new Promise(resolve => {
    const d = dialog('cb-ask', title);
    d.innerHTML = '<div class="cb-in"><h2>' + esc(title) + '</h2>' + (text ? '<p>' + esc(text) + '</p>' : '') +
      '<div class="cb-row"><button type="button" class="cb-btn" data-cb="no">Cancel</button>' +
      '<button type="button" class="cb-btn ' + (danger ? 'danger' : 'pri') + '" data-cb="yes">' + esc(ok) + '</button></div></div>';
    let yes = false;
    d.addEventListener('click', e => { const b = e.target.closest('[data-cb]'); if (b) { yes = b.dataset.cb === 'yes'; d.close(); } });
    d.addEventListener('close', () => resolve(yes));
    d.showModal();
  });
}
function askName(title, value) {   // resolves a name of 1 to 80 characters, or null
  return new Promise(resolve => {
    const d = dialog('cb-ask', title);
    d.innerHTML = '<form class="cb-in" method="dialog"><h2>' + esc(title) + '</h2>' +
      '<input class="cb-input" maxlength="80" autocomplete="off" aria-label="Name" value="' + esc(value) + '">' +
      '<div class="cb-row"><button type="button" class="cb-btn" data-cb="no">Cancel</button><button class="cb-btn pri">Save</button></div></form>';
    const input = d.querySelector('input');
    let name = null;
    d.querySelector('form').addEventListener('submit', e => { name = input.value.trim(); if (!name) { name = null; e.preventDefault(); } });
    d.querySelector('[data-cb=no]').addEventListener('click', () => d.close());
    d.addEventListener('close', () => resolve(name));
    d.showModal();
    input.select();
  });
}

let toastT;
function toast(text, undo) {
  document.querySelector('.cb-toast')?.remove();
  clearTimeout(toastT);
  const t = document.createElement('div');
  t.className = 'cb-toast';
  t.setAttribute('role', 'status');
  t.innerHTML = '<span>' + esc(text) + '</span>' + (undo ? '<button type="button">Undo</button>' : '');
  if (undo) t.querySelector('button').addEventListener('click', () => { t.remove(); undo(); });
  // A modal dialog makes the rest of the page inert, so the toast goes inside an open one.
  (document.querySelector('dialog[open]:last-of-type') || document.body).append(t);
  toastT = setTimeout(() => t.remove(), undo ? 10000 : 4000);
}

/* ---------------------------------------------------------------- choosing a person */
// Resolves {person}, {name} (a new one, when allowNew) or null.
function pickPerson({ title, allowNew, exclude }) {
  return new Promise(resolve => {
    const d = dialog('cb-pick', title);
    d.innerHTML = '<div class="cb-in"><div class="cb-head"><h2>' + esc(title) + '</h2>' + CLOSE + '</div>' +
      '<input class="cb-input" maxlength="80" autocomplete="off" aria-label="Name" placeholder="' + (allowNew ? 'Type a name' : 'Search names') + '">' +
      '<div class="cb-list" role="group" aria-label="People"><p class="cb-muted">Loading…</p></div></div>';
    const input = d.querySelector('input'), list = d.querySelector('.cb-list');
    let people = null, choice = null;
    const typed = () => input.value.trim(), same = (a, b) => a.toLowerCase() === b.toLowerCase();
    const matches = () => people.filter(p => p.id !== exclude && p.name.toLowerCase().includes(typed().toLowerCase()));
    const isNew = () => allowNew && typed() && !people.some(p => same(p.name, typed()));
    const draw = () => {
      if (!people) return;
      const found = matches();
      list.innerHTML = found.map(p => '<button type="button" data-id="' + p.id + '">' + facePic(p.cover) +
          '<span><b>' + esc(p.name) + '</b><small>' + plural(p.photos, 'photo') + '</small></span></button>').join('') +
        (isNew() ? '<button type="button" data-new="1"><span class="cb-face cb-plus" aria-hidden="true">+</span><span><b>New person “' + esc(typed()) + '”</b></span></button>'
          : found.length ? '' : '<p class="cb-muted">' + (typed() ? 'No one is called that yet.' : 'Nobody is named yet.') + '</p>');
    };
    const choose = b => { choice = b.dataset.new ? { name: typed() } : { person: people.find(p => p.id === +b.dataset.id) }; d.close(); };
    input.addEventListener('input', draw);
    input.addEventListener('keydown', e => {
      if (e.key !== 'Enter' || !people) return;
      e.preventDefault();
      // Enter takes a full name or the only choice. With several, it moves to the list, so half a
      // name never picks someone (or makes a new person) by itself.
      const exact = people.find(p => p.id !== exclude && same(p.name, typed())), all = list.querySelectorAll('button');
      if (exact) choose(list.querySelector('[data-id="' + exact.id + '"]'));
      else if (typed() && all.length === 1) choose(all[0]);
      else if (all.length) all[0].focus();
    });
    d.addEventListener('keydown', e => {
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      e.preventDefault();
      const all = [input, ...list.querySelectorAll('button')], i = all.indexOf(document.activeElement);
      all[Math.min(all.length - 1, Math.max(0, i + (e.key === 'ArrowDown' ? 1 : -1)))].focus();
    });
    list.addEventListener('click', e => { const b = e.target.closest('button'); if (b) choose(b); });
    d.querySelector('.cb-x').addEventListener('click', () => d.close());
    d.addEventListener('close', () => resolve(choice));
    d.showModal();
    input.focus();
    api('/m/api/people').then(r => { people = r.people; draw(); },
      e => { list.innerHTML = '<p class="cb-warn">Couldn’t load the names: ' + esc(e.message) + '</p>'; });
  });
}
// Asks who `target` ({faces: [ids]} or {group: key}) is and writes it. Resolves the Person, or null
// when nothing was chosen; throws when the write failed.
async function assign(title, target, exclude) {
  const choice = await pickPerson({ title, allowNew: true, exclude });
  if (!choice) return null;
  const add = p => target.faces ? api('/m/api/faces', { faces: target.faces, action: 'move', person: p.id })
    : api('/m/api/people/' + p.id + '/add', target);
  if (choice.person) return add(choice.person);
  try { return await api('/m/api/people', { name: choice.name, ...target }); }
  catch (e) {
    if (e.status !== 409 || !e.person) throw e;
    return await ask('“' + e.person.name + '” is already someone', '', 'Use ' + e.person.name) ? add(e.person) : null;
  }
}

/* ---------------------------------------------------------------- camera details, as text */
const one = v => { const t = v.toFixed(1); return t.endsWith('.0') ? t.slice(0, -2) : t; };
const good = v => typeof v === 'number' && Number.isFinite(v) && v > 0;
const fmt = {
  shutter(s) {
    if (!good(s)) return '';
    const n = 1 / s, whole = Math.round(n);
    return s < 1 && whole >= 2 && Math.abs(n - whole) <= .05 * whole ? '1/' + whole + ' s' : one(s) + ' s';
  },
  aperture: f => good(f) ? 'f/' + one(f) : '',
  iso: n => good(n) ? (n >= 10000 ? n.toLocaleString() : String(n)) : '',
  focal(mm, eq) {
    if (!good(mm)) return '';
    const shown = mm >= 10 ? Math.round(mm) : Math.round(mm * 10) / 10;
    return one(shown) + ' mm' + (good(eq) && Math.abs(eq - shown) >= 1 ? ' (' + Math.round(eq) + ' mm full-frame)' : '');
  },
  ev(v) {
    if (typeof v !== 'number' || !Number.isFinite(v)) return '';
    const size = one(Math.abs(v));
    return size === '0' ? '0 EV' : (v < 0 ? '−' : '+') + size + ' EV';
  },
  size: b => !good(b) ? '' : b >= 1e9 ? one(b / 1e9) + ' GB' : b >= 1e6 ? one(b / 1e6) + ' MB' : one(b / 1e3) + ' KB',
  resolution(w, h, mp) {
    const known = good(w) && good(h), m = good(mp) ? mp : known ? w * h / 1e6 : 0;
    return [known ? w + ' × ' + h : '', m ? one(m) + ' MP' : ''].filter(Boolean).join(' · ');
  },
  // The camera's own clock, shown as it reads; the offset only names the zone.
  taken(text, offset) {
    const t = /^(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)/.exec(text || '');
    if (!t) return '';
    const [y, mo, d, h, mi, s] = t.slice(1).map(Number), when = new Date(y, mo - 1, d, h, mi, s);
    if (when.getMonth() !== mo - 1 || when.getDate() !== d) return '';
    const o = /^([+-])(\d\d):(\d\d)$/.exec(offset || '');
    const zone = offset === 'Z' || (o && !+o[2] && !+o[3]) ? ' UTC'
      : o ? ' UTC' + (o[1] === '-' ? '−' : '+') + +o[2] + (+o[3] ? ':' + o[3] : '') : '';
    return longDate(text.slice(0, 10).replaceAll(':', '-')) + ' · ' +
      new Date(2000, 0, 1, h, mi, s).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' }) + zone;
  },
  gps: g => g ? g.map(v => (v < 0 ? '−' : '') + Math.abs(v).toFixed(5)).join(', ') : '',
};
function longDate(iso) {
  const [y, m, d] = iso.split('-').map(Number);
  return WEEKDAYS[new Date(y, m - 1, d).getDay()] + ', ' + MONTHS[m - 1] + ' ' + d + ' ' + y;
}
function infoHTML(i) {
  const summary = [fmt.shutter(i.shutter_s), fmt.aperture(i.aperture), good(i.iso) ? 'ISO ' + fmt.iso(i.iso) : '', fmt.focal(i.focal_mm)].filter(Boolean).join(' · ');
  const rows = [
    ['Taken', fmt.taken(i.taken, i.offset)], ['Camera', i.camera], ['Lens', i.lens],
    ['Focal length', fmt.focal(i.focal_mm, i.focal_35mm)], ['Exposure comp.', fmt.ev(i.ev)], ['Mode', i.program],
    ['Metering', i.metering], ['Flash', i.flash], ['White balance', i.white_balance], ['Focus', i.focus_mode],
    ['Format', i.format], ['Size', fmt.size(i.bytes)], ['Resolution', fmt.resolution(i.width, i.height, i.megapixels)],
    ['Place', i.place], ['Coordinates', fmt.gps(i.gps)],
  ].filter(([, v]) => v);
  const at = i.gps && i.gps.map(v => v.toFixed(6));
  return (summary ? '<p class="cb-sum">' + esc(summary) + '</p>' : '') +
    '<dl class="cb-dl">' + rows.map(([k, v]) => '<dt>' + k + '</dt><dd>' + esc(v) + '</dd>').join('') + '</dl>' +
    (at ? '<p><a href="https://www.openstreetmap.org/?mlat=' + at[0] + '&amp;mlon=' + at[1] + '#map=15/' + at[0] + '/' + at[1] +
      '" target="_blank" rel="noreferrer">Open in a map</a></p>' : '');
}
const infoFailure = e => e.status === 404 ? 'This photo isn’t in the library index any more.'
  : e.status === 415 ? 'This file’s details can’t be read.' : 'Couldn’t load the camera details: ' + e.message + '.';

/* ---------------------------------------------------------------- Find in Lightroom (DAN-427) */
const LR = {   // status: [title, what it means]
  in_picked: ['In your Picked album', 'Lightroom Classic has it in the Picked album, which syncs to the phone. Culling Bay can’t see whether Adobe has finished syncing it.'],
  picked_not_mirrored: ['Picked, not in Picked yet', 'It is picked in Lightroom Classic and in Smart Picked, but not in the regular Picked album that syncs to the phone.'],
  picked_mirror_unknown: ['Picked, mirror not confirmed', 'It was picked at the last sync, but the Picked mirror has not reported it, so Culling Bay can’t say whether it is in Picked.'],
  unpicked_pending_removal: ['No longer picked', 'The mirror has not yet taken it out of the Picked album. The RAW and its edits stay in Lightroom Classic.'],
  not_picked: ['In Lightroom Classic, not picked', 'Only picked photos go to Lightroom on the phone.'],
  rejected: ['Rejected in Lightroom Classic', 'It will not go to the phone.'],
  not_imported: ['Not in Lightroom Classic', 'Lightroom Classic’s last report doesn’t include this file.'],
  ambiguous: ['More than one photo fits', 'More than one library photo fits this file name on that day.'],
  unmatched: ['Couldn’t identify this photo', 'No photo in the Culling Bay library matches this one by name and day.'],
  unknown: ['Nothing known about it yet', 'Lightroom Classic hasn’t reported to Culling Bay yet.'],
};
const LR_STEPS = {
  use_cull: () => 'To send it to the phone, pick it in Cull or in Lightroom Classic, then sync.',
  reconcile: () => 'On the Mac, choose Library, Plug-in Extras, Mirror Picked now. With the automatic mirror on, it follows within about five minutes while Lightroom Classic is open.',
  import: () => 'Import the day’s folder into Lightroom Classic the usual way, then pick it.',
  check_sync: () => 'If it is not on the phone yet, check that Lightroom Classic’s sync is running, then pull to refresh Albums on the phone.',
  open_mac: () => 'Open Lightroom Classic on the Mac and let it sync; the last known state is shown above.',
  identify_manually: hint => hint ? 'Lightroom Classic has ' + hint.file + ' with the same capture time. If that is this photo, it was renamed.'
    : 'Find it by hand with the name and time above; Culling Bay can’t tell which photo it is.',
};
const ago = s => s == null ? 'at an unknown time' : s < 90 ? 'just now' : s < 3600 ? Math.floor(s / 60) + ' min ago'
  : s < 172800 ? Math.floor(s / 3600) + ' h ago' : Math.floor(s / 86400) + ' days ago';
function searchBox(name, when) {
  return '<div class="cb-find"><code>' + esc(name) + '</code><button type="button" class="cb-btn pri" data-cb="copy" data-text="' + esc(name) + '">Copy name</button></div>' +
    (when ? '<p class="cb-muted">' + esc(when) + '</p>' : '') +
    '<p class="cb-muted">In Lightroom Classic, open All Photographs in the Library, press Cmd+F and paste the name.</p>';
}
function lightroomHTML(r, file) {
  const lr = r.lightroom && r.lightroom.catalog === 'in' ? r.lightroom : null, q = r.query, [title, why] = LR[r.status] || LR.unknown;
  const copies = lr ? (lr.virtual_copies || []).length : 0;
  const facts = !lr ? [] : [
    lr.pick == null ? '' : lr.pick === 1 ? 'Picked' : lr.pick === -1 ? 'Rejected' : 'Not flagged',
    lr.rating > 0 ? '★'.repeat(lr.rating) : '', lr.in_smart ? 'In Smart Picked' : '',
    lr.in_picked == null ? '' : lr.in_picked ? 'In Picked' : 'Not in Picked', copies ? copies + ' virtual cop' + (copies === 1 ? 'y' : 'ies') : '',
  ].filter(Boolean);
  const steps = [...new Set(r.next_steps || [])].filter(s => LR_STEPS[s]).map(s => LR_STEPS[s](r.hint));
  const f = r.freshness || {};
  return '<p class="cb-status"><b>' + esc(title) + '</b></p><p>' + esc(why) + '</p>' +
    (facts.length ? '<p class="cb-muted">' + esc(facts.join(' · ')) + '</p>' : '') +
    searchBox(q ? q.text : file, q && q.date ? 'Taken ' + longDate(q.date) + (q.time ? ' · ' + q.time : '') : '') +
    (copies ? '<p class="cb-muted">The virtual copies share this file name. The original is the one without a copy name.</p>' : '') +
    (steps.length ? '<h4>What to do</h4>' + steps.map(s => '<p>' + esc(s) + '</p>').join('') : '') +
    '<p class="' + (f.state === 'fresh' ? 'cb-muted' : 'cb-warn') + '">' + (f.state === 'fresh' || f.state === 'stale'
      ? 'Lightroom Classic last reported ' + ago(f.age_s) + (f.state === 'stale' ? ', so this may be out of date. The Mac may be off or Lightroom closed.' : '.')
      : 'Lightroom Classic hasn’t reported to Culling Bay.') + '</p>';
}
async function copyText(text, inside) {
  try { await navigator.clipboard.writeText(text); return true; }
  catch {   // the tailnet address is plain http, where there is no clipboard API
    const t = document.createElement('textarea');
    t.value = text; t.className = 'cb-offscreen';
    inside.append(t); t.select();
    const ok = document.execCommand('copy');
    t.remove();
    return ok;
  }
}

/* ---------------------------------------------------------------- the people in a photo */
function faceRow(f) {
  const p = f.person, s = f.suggestion;
  const b = (act, text, cls) => '<button type="button" class="cb-link' + (cls || '') + '" data-cb="' + act + '" data-face="' + f.id + '">' + esc(text) + '</button>';
  return '<li>' + facePic(f.id) + '<div><b>' + (p ? '<a href="/m/gallery.html#/person/' + p.id + '">' + esc(p.name) + '</a>' : s ? esc(s.name) + '?' : 'Unnamed') + '</b>' +
    (p && f.how === 'auto' ? '<small>Filed by the PC</small>' : !p && s ? '<small>Might be</small>' : '') +
    '<span class="cb-fix">' + (!p && s ? b('is', 'Yes, it’s ' + s.name) : '') + (p ? b('not', 'Not ' + p.name) : '') +
    b('who', p ? 'Someone else…' : 'Name…') + b('ignore', 'Not a face', ' danger') + '</span></div></li>';
}

/* ---------------------------------------------------------------- the drawer */
// details({id, file}) opens it, or shows another photo in the one already open. onClose(changed)
// is told whether any face was fixed.
let D = null;   // {el, photo, seq, faces, changed, onClose, abort}
function details(photo, onClose) {
  if (!D) {
    const el = dialog('cb-drawer', 'Photo details');
    D = { el, seq: 0, changed: false };
    el.addEventListener('close', () => { const was = D; D = null; was.abort?.abort(); was.onClose?.(was.changed); });
    el.addEventListener('click', drawerClick);
  }
  D.photo = photo; D.onClose = onClose; D.faces = [];
  D.el.innerHTML = '<div class="cb-in"><div class="cb-head"><h2 tabindex="-1" autofocus>' + esc(photo.file) + '</h2>' + CLOSE + '</div>' +
    '<section><h3>Find in Lightroom</h3><div data-part="lr" aria-live="polite"><p class="cb-muted">Checking Lightroom Classic’s last report…</p></div></section>' +
    '<section><h3>Camera</h3><div data-part="info" aria-live="polite"><p class="cb-muted">Reading the file…</p></div></section>' +
    '<section data-people hidden><h3>People</h3><div data-part="faces"></div><p class="cb-warn" data-part="msg" role="status"></p></section></div>';
  const seq = ++D.seq, wait = D.el.open ? 180 : 0;   // stepping through photos asks only for the one you stop on
  D.abort?.abort();
  D.abort = new AbortController();
  if (!D.el.open) D.el.showModal();
  setTimeout(() => { if (D && D.seq === seq) loadDrawer(seq); }, wait);
}
const part = name => D.el.querySelector('[data-part="' + name + '"]');
function loadDrawer(seq) {
  const { photo, abort } = D, here = () => D && D.seq === seq;
  const fill = (name, url, html, failed) => api(url, null, abort.signal).then(
    r => { if (here()) part(name).innerHTML = html(r); },
    e => { if (here() && e.name !== 'AbortError') part(name).innerHTML = failed(e); });
  fill('info', '/m/api/info/' + photo.id, infoHTML, e => '<p class="cb-warn">' + esc(infoFailure(e)) + '</p>');
  fill('lr', '/m/api/find-in-lightroom?id=' + photo.id, r => lightroomHTML(r, photo.file),
    e => '<p class="cb-warn">Couldn’t check Lightroom: ' + esc(e.message) + '. Searching by name still works.</p>' + searchBox(photo.file, ''));
  loadFaces(seq);
}
async function loadFaces(seq) {
  let faces;
  try { faces = (await api('/m/api/photo/' + D.photo.id + '/faces', null, D.abort.signal)).faces; }
  catch (e) {
    if (!D || D.seq !== seq || e.name === 'AbortError' || e.status === 404) return;   // a server without People says nothing
    D.el.querySelector('[data-people]').hidden = false;
    part('msg').textContent = 'Couldn’t load the people: ' + e.message + '.';
    return;
  }
  if (!D || D.seq !== seq) return;
  D.faces = faces;
  part('faces').innerHTML = '<ul class="cb-faces">' + faces.map(faceRow).join('') + '</ul>';
  D.el.querySelector('[data-people]').hidden = !faces.length;
}
async function drawerClick(e) {
  const b = e.target.closest('[data-cb]');
  if (!b) { if (e.target.closest('a[href*="#/person/"]') && location.pathname.endsWith('/gallery.html')) D.el.close(); return; }
  const act = b.dataset.cb;
  if (act === 'close') return D.el.close();
  if (act === 'copy') {
    const ok = await copyText(b.dataset.text, D.el);
    b.textContent = ok ? 'Copied ✓' : 'Couldn’t copy: select the name';
    return;
  }
  const f = D.faces.find(x => x.id === +b.dataset.face), seq = D.seq;
  if (!f || D.busy) return;
  const mine = D;
  mine.busy = true;
  part('msg').textContent = '';
  try {
    let done = true;
    if (act === 'is') await api('/m/api/people/' + f.suggestion.id + '/review', { yes: [f.id], no: [] });
    else if (act === 'not') await api('/m/api/faces', { faces: [f.id], action: 'not', person: f.person.id });
    else if (act === 'who') done = !!await assign('Who is this?', { faces: [f.id] }, f.person && f.person.id);
    else if (act === 'ignore') {
      done = await ask('Hide this face?', 'For something that isn’t a face, or a stranger. It is hidden everywhere in Culling Bay.', 'Hide face', true);
      if (done) await api('/m/api/faces', { faces: [f.id], action: 'ignore' });
    }
    if (done) { mine.changed = true; if (D === mine && D.seq === seq) await loadFaces(seq); }
  } catch (err) {
    if (D === mine && D.seq === seq) part('msg').textContent = 'Couldn’t save that: ' + err.message + '.';
  } finally { mine.busy = false; }
}

/* ---------------------------------------------------------------- import status */
let imp = null, impT = 0;
const folderDay = f => { const m = /^(\d{4})-(\d\d)-(\d\d)$/.exec(f || ''); return m && MONTHS[m[2] - 1] ? +m[3] + ' ' + MONTHS[m[2] - 1] : f || ''; };
function importLine() {   // [text, needs attention]
  if (!imp || !imp.folder) return null;
  const day = folderDay(imp.folder);
  if (imp.state === 'running') return [['Importing ' + day, imp.step, imp.done != null && imp.total != null ? imp.done + '/' + imp.total : ''].filter(Boolean).join(' · '), false];
  if (imp.state === 'waiting_copy') return ['Waiting for the card copy to finish: ' + day, false];
  if (imp.state === 'stalled') return ['The import of ' + day + ' has said nothing for 20 minutes' + (imp.step ? ' (last step: ' + imp.step + ')' : ''), true];
  return null;
}
function lastImport() {
  const last = imp && imp.last, at = last && new Date(last.finished_at);
  if (!last) return '';
  return 'Last import: ' + folderDay(last.folder) + ' shoot' + (Number.isNaN(at.getTime()) ? '' : ', finished ' + at.getDate() + ' ' + MONTHS[at.getMonth()] + ' ' +
    String(at.getHours()).padStart(2, '0') + ':' + String(at.getMinutes()).padStart(2, '0'));
}
function paintImport() {
  const line = importLine();
  for (const el of document.querySelectorAll('[data-cb-import]')) {
    el.hidden = !line;
    el.classList.toggle('warn', !!line && line[1]);
    if (el.textContent !== (line ? line[0] : '')) el.textContent = line ? line[0] : '';
  }
  for (const el of document.querySelectorAll('[data-cb-last-import]')) el.textContent = lastImport();
  paintSyncChip();
}
async function pollImport() {
  clearTimeout(impT);
  if (document.hidden) return;
  try { imp = await api('/m/api/ingest-status'); } catch { imp = null; }
  paintImport();
  clearTimeout(impT);
  impT = setTimeout(pollImport, imp && imp.state === 'running' ? 10000 : 60000);
}

/* ---------------------------------------------------------------- unified studio bar & sync popover (DAN-518, DAN-524) */
let syncData = null, syncOpen = false, syncTrigger = null, syncPop = null, unsentAction = null;
const isPublicHost = () => location.hostname === 'photos.dannywhite.co';

function activeModule() {
  const p = location.pathname;
  if (p.endsWith('/practice.html')) return 'practice';
  if (p.endsWith('/gallery.html')) return location.hash.startsWith('#/people') || location.hash.startsWith('#/person/') || location.hash.startsWith('#/group/') || location.hash.startsWith('#/faces/') || location.hash.startsWith('#/review/') ? 'people' : 'gallery';
  if (p === '/' || p === '/index.html') return 'monitor';
  return 'cull';
}
function paintStudioActive() {
  const mod = activeModule();
  for (const a of document.querySelectorAll('.cb-studio-mods a')) {
    const on = a.dataset.mod === mod;
    a.classList.toggle('on', on);
    if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
}
function paintSyncChip() {
  if (!syncTrigger) return;
  const unsentDays = syncData?.unsent_days?.length || 0;
  const queued = syncData?.queued_lr || 0;
  const failed = syncData?.failed_total || 0;
  const ing = importLine();
  let cls = 'ok', text = 'Synced';
  const parts = [];
  if (ing) parts.push(ing[1] ? 'Ingest stalled' : 'Importing…');
  if (unsentDays) parts.push(unsentDays + ' unsent');
  if (failed) parts.push(failed + ' merge ' + (failed === 1 ? 'issue' : 'issues'));
  if (!parts.length && queued) parts.push(queued + ' waiting for LR');
  if (parts.length) {
    text = parts.join(' · ');
    cls = (ing && ing[1]) || failed ? 'warn' : unsentDays ? 'warn' : 'info';
  }
  syncTrigger.innerHTML = '<span class="cb-dot ' + cls + '" aria-hidden="true"></span><span class="cb-num">' + esc(text) + '</span>';
  if (syncOpen && syncPop) renderSyncPop();
}
function renderSyncPop() {
  if (!syncPop) return;
  const d = syncData || { unsent_days: [], unsent_decisions: 0, queued_lr: 0, failed_total: 0, failed_merges: [] };
  const unsentN = d.unsent_days.length;
  const ing = importLine();
  const last = lastImport();
  const unsentHtml = unsentN
    ? '<div class="cb-sync-row"><span><b>' + plural(unsentN, 'day') + ' unsent</b><small>' + plural(d.unsent_decisions, 'decision') + ' ready for Lightroom</small></span>' +
      '<button type="button" class="cb-btn pri" data-sync="send">Send</button></div>'
    : '<p class="cb-muted">All local cull decisions have been sent.</p>';
  const lrHtml = d.queued_lr
    ? '<div class="cb-sync-row"><span><b>' + plural(d.queued_lr, 'decision') + ' queued for Lightroom</b><small>Waiting for Lightroom Classic sync on Mac</small></span></div>'
    : '<p class="cb-muted">No pending decisions waiting for Lightroom.</p>';
  const ingHtml = ing
    ? '<p class="' + (ing[1] ? 'cb-warn' : 'cb-muted') + '">' + esc(ing[0]) + '</p>'
    : '<p class="cb-muted">' + esc(last || 'Ingest watcher idle.') + '</p>';
  const failHtml = d.failed_total
    ? d.failed_merges.slice(0, 6).map(m =>
        '<div class="cb-sync-row"><span><b>' + esc(m.file || m.kind.toUpperCase()) + ' · ' + esc(m.day.split('/').pop()) + '</b><small>' +
        esc(m.error || m.status) + (m.sources ? ' · ' + m.sources + ' RAWs kept intact' : '') + '</small></span>' +
        '<a class="cb-btn" href="/m/#/day/' + m.day.split('/').map(encodeURIComponent).join('/') + '">Open</a></div>').join('') +
      (d.failed_total > 6 ? '<p class="cb-muted">Showing 6 of ' + d.failed_total + ' failed/refused merges.</p>' : '')
    : '<p class="cb-muted">No failed or refused merges.</p>';
  syncPop.innerHTML =
    '<div class="cb-sync-sec"><h5>Unsent culls <span class="cb-num">' + unsentN + '</span></h5>' + unsentHtml + '</div>' +
    '<div class="cb-sync-sec"><h5>Lightroom sync</h5>' + lrHtml + '</div>' +
    '<div class="cb-sync-sec"><h5>Ingest pipeline</h5>' + ingHtml + '</div>' +
    (!isPublicHost() ? '<div class="cb-sync-sec"><h5>Failed / refused merges <span class="cb-num' + (d.failed_total ? ' warn' : '') + '">' + d.failed_total + '</span></h5>' + failHtml + '</div>' : '');
}
async function refreshSync() {
  if (isPublicHost()) { paintSyncChip(); return; }
  try { syncData = await api('/m/api/sync-summary'); } catch { /* leave previous */ }
  paintSyncChip();
}
function mountStudioBar() {
  if (!document.documentElement.classList.contains('wide') || document.querySelector('.cb-studio-bar')) return;
  const pub = isPublicHost();
  const bar = document.createElement('nav');
  bar.className = 'cb-studio-bar';
  bar.setAttribute('aria-label', 'Culling Bay modules');
  bar.innerHTML =
    '<a class="cb-studio-brand" href="/m/"><span class="cb-studio-dot" aria-hidden="true"></span><span>Culling Bay</span></a>' +
    '<div class="cb-studio-mods">' +
      '<a href="/m/" data-mod="cull">Cull</a>' +
      '<a href="/m/gallery.html" class="glink" data-mod="gallery">Gallery</a>' +
      (pub ? '' : '<a href="/m/gallery.html#/people" class="people-link" data-mod="people">People</a>') +
      '<a href="/m/practice.html" class="plink" data-mod="practice">Practice</a>' +
      '<a href="/" class="monitor-link" data-mod="monitor">' + (pub ? 'Photography' : 'Monitor') + '</a>' +
    '</div>' +
    '<div class="cb-studio-right">' +
      '<button type="button" class="cb-sync-btn" aria-expanded="false" aria-haspopup="dialog"><span class="cb-dot ok"></span><span>Synced</span></button>' +
      '<div class="cb-sync-pop" role="dialog" aria-label="Sync and pipeline status" hidden></div>' +
    '</div>';
  document.documentElement.classList.add('has-studio');
  document.body.prepend(bar);
  syncTrigger = bar.querySelector('.cb-sync-btn');
  syncPop = bar.querySelector('.cb-sync-pop');
  paintStudioActive();
  window.addEventListener('hashchange', paintStudioActive);
  syncTrigger.addEventListener('click', e => {
    e.stopPropagation();
    syncOpen = !syncOpen;
    syncPop.hidden = !syncOpen;
    syncTrigger.setAttribute('aria-expanded', String(syncOpen));
    if (syncOpen) { renderSyncPop(); refreshSync(); }
  });
  syncPop.addEventListener('click', e => {
    const b = e.target.closest('[data-sync="send"]');
    if (b) {
      syncOpen = false; syncPop.hidden = true; syncTrigger.setAttribute('aria-expanded', 'false');
      if (unsentAction) unsentAction(); else location.href = '/m/#send-all';
      return;
    }
    if (e.target.closest('a[href]')) {
      syncOpen = false; syncPop.hidden = true; syncTrigger.setAttribute('aria-expanded', 'false');
    }
  });
  document.addEventListener('click', e => {
    if (syncOpen && !bar.contains(e.target)) {
      syncOpen = false; syncPop.hidden = true; syncTrigger.setAttribute('aria-expanded', 'false');
    }
  });
  document.addEventListener('keydown', e => {
    if (syncOpen && e.key === 'Escape') {
      syncOpen = false; syncPop.hidden = true; syncTrigger.setAttribute('aria-expanded', 'false');
      syncTrigger.focus();
    }
  });
  refreshSync();
}
function setSyncHooks({ unsentDays, onSendAll } = {}) {
  if (onSendAll) unsentAction = onSendAll;
  if (Array.isArray(unsentDays)) {
    syncData = Object.assign({ queued_lr: 0, failed_total: 0, failed_merges: [] }, syncData || {}, {
      unsent_days: unsentDays.map(d => ({ day: d.day, count: d.unsent || 0 })),
      unsent_decisions: unsentDays.reduce((t, d) => t + (d.unsent || 0), 0),
    });
    paintSyncChip();
  }
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) pollImport(); });
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => { mountStudioBar(); pollImport(); });
else { mountStudioBar(); pollImport(); }

return { esc, api, plural, faceImg, facePic, dialog, ask, askName, toast, pickPerson, assign, details, detailsOpen: () => !!D, paintImport, refreshSync, setSyncHooks, fmt };
})();
