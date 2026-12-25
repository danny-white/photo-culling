/* Culling Bay: cull a day from the NAS beside Lightroom. Phones normally get the native app
   link, with a web view for direct links to days containing merged stacks.
   Plain JavaScript, no build step. Talks to /m/api (review/mobile.py); every tap is saved on the
   PC at once, through a retry queue that survives a dropped connection or a reload.
   Optional likely-rejects pass on scored days, then: days -> cards (details rail, burst picker, focus check) -> rejects review,
   with a soft goal of stacks to keep: a third of the day's, at most 10 an hour of shooting. */
(async () => {
'use strict';

const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const stem = f => f.replace(/\.[^.]+$/, '');
const view = $('#view');
const NOTE_PREFIX = 'Burst reject · kept ';
const BAND_MIN = 80;        // px: a 1:1 band shorter than this isn't worth showing

const IC = {
  x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/></svg>',
  check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  undo: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 14L4 9l5-5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
  star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1 5.8L12 16.8l-5.2 2.8 1-5.8-4.3-4.1 5.9-.8z" fill="currentColor"/></svg>',
  back: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  stack: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="4" width="13" height="11" rx="2" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M4 8v10a2 2 0 0 0 2 2h10" fill="none" stroke="currentColor" stroke-width="1.9"/></svg>',
  grid: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.9"/><rect x="13" y="4" width="7" height="7" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.9"/><rect x="4" y="13" width="7" height="7" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.9"/><rect x="13" y="13" width="7" height="7" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.9"/></svg>',
};

const S = {
  screen: 'days', days: null, day: null, stacks: [], dec: {},
  pass: 2, cursor: 0, hist: [], picker: null,
  sheet: false, focus: null, gridFrom: null, gridFilter: 'all',
};

/* ---------------------------------------------------------------- server */
const img = (id, size) => '/m/api/img/' + id + '?s=' + size;
const hdrRevision = key => key ? '&hdr=' + encodeURIComponent(key) : '';
const panoRevision = f => f.pano_key ? '&pano=' + encodeURIComponent(f.pano_key) : '';
// Pass warm=0 so prefetched views share the exact URL as displayed cards without flooding
// the server's single-slot RAW decode queue; warmUpcoming() warms only the current & next cards.
const viewImage = f => img(f.id, 'view') + '&warm=0' + hdrRevision(f.hdr_key) + panoRevision(f);
const thumbImage = f => img(f.id, 'thumb') + panoRevision(f);
const dayPath = day => day.split('/').map(encodeURIComponent).join('/');
function newId() {
  const b = new Uint8Array(12);
  crypto.getRandomValues(b);                  // randomUUID needs HTTPS; this works over plain http
  return Date.now().toString(36) + '-' + Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
}
const store = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} };
const recall = (k, d) => { try { const v = JSON.parse(localStorage.getItem(k)); return v === null ? d : v; } catch (_) { return d; } };
const sleep = ms => new Promise(res => setTimeout(res, ms));
const WRITE_TIMEOUT = 15000;   // a PC that doesn't answer (asleep, in Windows) is Offline after this
const READ_TIMEOUT = 30000;
async function timed(url, opts, ms) {   // fetch, aborted after ms; null when nothing came back
  const ctrl = new AbortController(), t = setTimeout(() => ctrl.abort(), ms);
  try { return await fetch(url, Object.assign({ signal: ctrl.signal }, opts)); }
  catch (_) { return null; }
  finally { clearTimeout(t); }
}
const errorOf = async r => (await r.json().catch(() => ({}))).error || 'HTTP ' + r.status;
async function getJSON(url) {   // a read; no-cache revalidates, so the server's ETag can answer 304
  const r = await timed(url, { cache: 'no-cache' }, READ_TIMEOUT);
  if (!r) throw new Error('no answer from the PC');
  if (!r.ok) throw new Error(await errorOf(r));
  return r.json();
}
// desktop.js replaces the phone page at DOMContentLoaded. Retain the original app shell
// only for a linked day with merges, and reuse the response when opening it.
let linkedDay;
if (window.cbPhone) {
  const day = dayFromHash(), app = $('#app');
  if (!day) return;
  if (document.readyState === 'loading') await new Promise(resolve => document.addEventListener('DOMContentLoaded', resolve, { once: true }));
  try { linkedDay = await getJSON('/m/api/day/' + dayPath(day)); }
  catch (_) { return; }
  if (day !== dayFromHash() || !linkedDay.stacks.some(s => s.merged)) return;
  document.documentElement.classList.remove('phone');
  document.body.replaceChildren(app);
}
let lastInputKey = false;   // after a mouse click focus stays off the controls, so Enter can save a burst
addEventListener('keydown', () => { lastInputKey = true; }, true);
addEventListener('pointerdown', () => { lastInputKey = false; }, true);
// One write, with the header the server asks for; null when the PC didn't answer.
const write = (method, url, body) => timed(url, { method, headers: { 'Content-Type': 'application/json', 'X-Culling-Bay': '1' },
  body: JSON.stringify(body) }, WRITE_TIMEOUT);

/* ---------------------------------------------------------------- the write queue
   Every tap goes through one queue in localStorage (cbm-queue), shared by all the app's tabs and
   sent in order within each day, so a decide followed by its undo cannot arrive the other way round.
   Each item has an id, and every change re-reads the key, changes it and writes it back, so two
   tabs never wipe each other's taps. Only one tab sends at a time: navigator.locks where the
   browser has it (https or localhost), else a lease key the sending tab keeps renewing.
   - no answer in 15 s, or no connection: "Offline", tried again every 4 s;
   - 5xx: keep the write and its reason, and retry twice at 4 s intervals. Other days can proceed
     while this one is waiting. After that, the user can retry it from the banner;
   - 409 on an undo: the tap is still in force (it reached Lightroom), so it goes back on the card
     and in Undo: "Not undone: <reason>" (the iPhone's queueDropped);
   - another 4xx on a decide: the request itself is wrong and is dropped; the card goes back to
     what it was, and "N taps not saved" stays up with the reason until dismissed;
   - another 4xx: dropped, with a toast.
   Sending again is safe: decide is idempotent by action_id, undo and progress by nature. Only
   the newest queued position per day is kept, and the banner counts taps, not positions. */
const QKEY = 'cbm-queue', LEASE = 'cbm-queue-lease', LOST = 'cbm-lost', DROP = 'cbm-drop';
const LEASE_MS = WRITE_TIMEOUT + 5000;
const RETRY_MS = 4000, MAX_ATTEMPTS = 3;
const TAB = newId();
const Q = { busy: false, offline: false, retryT: 0 };
const kindOf = url => (/\/decide$/.test(url) ? 'decide' : /\/undo$/.test(url) ? 'undo' : /\/progress$/.test(url) ? 'progress' : 'other');
const dayOfUrl = url => { const m = url.match(/\/day\/(.+)\/progress$/); try { return m ? decodeURIComponent(m[1]) : null; } catch (_) { return null; } };
function qRead() {
  let items = recall(QKEY, []);
  if (!Array.isArray(items)) items = [];
  items = items.filter(it => it && typeof it.url === 'string');
  if (items.some(it => !it.id)) {   // saved by an older version: give each an id, once
    const actionDays = new Map(items.filter(it => kindOf(it.url) === 'decide').map(it => [it.body?.action_id, it.body?.day]));
    items = items.map(it => it.id ? it : { ...it, id: newId(), kind: kindOf(it.url),
      day: it.day || it.body?.day || dayOfUrl(it.url) || actionDays.get(it.body?.action_id) });
    store(QKEY, items);
  }
  return items;
}
function qChange(fn) { const items = fn(qRead()); store(QKEY, items); return items; }
const tapsIn = items => items.filter(it => it.kind === 'decide' || it.kind === 'undo').length;
const paused = it => it.refusal?.attempts >= MAX_ATTEMPTS;
function send(method, url, body, day) {
  const it = { id: newId(), kind: kindOf(url), method, url, body, day };
  qChange(items => {
    if (it.kind === 'progress') {
      const first = items.find(x => x.day === day);   // this day's first write may be in flight
      items = items.filter(x => x === first || x.kind !== 'progress' || x.day !== day);
    }
    return items.concat(it);
  });
  showNet();
  pump();
}
async function withQueueLock(fn) {   // false when another tab is sending
  if (navigator.locks) return navigator.locks.request('cbm-queue', { ifAvailable: true }, lock => (lock ? fn() : false));
  const held = () => recall(LEASE, null), now = Date.now(), l = held();
  if (l && l.tab !== TAB && l.until > now) return false;
  store(LEASE, { tab: TAB, until: now + LEASE_MS });
  await sleep(40);                      // two tabs taking it at once: the last write wins
  if ((held() || {}).tab !== TAB) return false;
  try { return await fn(); } finally { if ((held() || {}).tab === TAB) localStorage.removeItem(LEASE); }
}
const renewLease = () => { if (!navigator.locks) store(LEASE, { tab: TAB, until: Date.now() + LEASE_MS }); };
// A tab closed or reloaded while sending leaves no lease behind for the others to wait out.
addEventListener('pagehide', () => { if ((recall(LEASE, null) || {}).tab === TAB) localStorage.removeItem(LEASE); });
async function pump() {
  if (Q.busy) return;
  Q.busy = true;
  clearTimeout(Q.retryT);
  let wake;
  try { wake = await withQueueLock(sendQueued); } finally { Q.busy = false; }
  if (wake === false && qRead().length) wake = Date.now() + 1000;   // another tab is on it
  if (typeof wake === 'number') Q.retryT = setTimeout(pump, Math.max(0, wake - Date.now()));
}
function nextWrite(items) {
  const seen = new Set(), now = Date.now();
  let wake = null;
  for (const it of items) {
    // An older queued Undo without a day is a barrier until earlier writes have finished.
    if (!it.day && seen.size) break;
    if (seen.has(it.day)) continue;
    seen.add(it.day);
    if (!paused(it)) {
      const retryAt = it.refusal?.retryAt || 0;
      if (retryAt <= now) return { it };
      wake = wake === null ? retryAt : Math.min(wake, retryAt);
    }
    if (!it.day) break;
  }
  return { wake };
}
async function sendQueued() {
  for (;;) {
    const { it, wake } = nextWrite(qRead());
    if (!it) { showNet(); return wake; }
    renewLease();
    const r = await write(it.method, it.url, it.body);
    Q.offline = !r;
    if (!r) {
      showNet();
      return Date.now() + RETRY_MS;
    }
    if (r.status >= 500) {
      const reason = await errorOf(r);
      qChange(items => items.map(x => x.id === it.id ? { ...x, refusal: {
        attempts: (x.refusal?.attempts || 0) + 1, retryAt: Date.now() + RETRY_MS, reason,
      } } : x));
      showNet();
      continue;
    }
    const err = r.ok ? null : await errorOf(r);
    // a decide the PC refused takes its queued undo with it (that would only be refused too)
    qChange(items => items.filter(x => x.id !== it.id &&
      !(err && it.kind === 'decide' && x.kind === 'undo' && x.body.action_id === it.body.action_id)));
    if (err) dropped(it, r.status, err);
    else if (it.kind === 'undo') undoSaved(it, await r.json().catch(() => null));
    showNet();
  }
}
// The PC's answer to an Undo says whether the day is still finished. It stays finished when every stack
// still has a decision; otherwise it is reopened, and the toast and the days list say why. An older PC
// sends no `finished`: the list is read again, as it always was.
const needDecision = n => (typeof n === 'number' ? n + (n === 1 ? ' stack needs' : ' stacks need') + ' a decision' : 'some stacks may need a decision');
function undoSaved(it, body) {
  const reopened = !!(body && body.reopened);
  if (reopened) toast('Day reopened: ' + needDecision(body.open_stacks));
  if (reopened || (!(body && body.finished) && S.days?.some(d => d.day === it.day && d.finished))) refreshDayList();
}
function retryPaused() {
  qChange(items => items.map(it => paused(it) ? { ...it, refusal: { ...it.refusal, attempts: 0, retryAt: 0 } } : it));
  showNet();
  pump();
}
// The banners: Offline or PC refused (with the taps still waiting), and taps the PC refused.
function netInner() {
  const items = qRead(), n = tapsIn(items), lost = recall(LOST, null);
  const blocked = items.find(paused), failed = blocked || items.find(it => it.refusal);
  const wait = n ? ' · ' + n + ' waiting to save' : '';
  return (Q.offline && items.length ? '<p>Offline' + wait + '</p>' : '') +
    (failed ? '<p>PC refused: ' + esc(failed.refusal.reason) + wait + (blocked
      ? ' · Automatic retries paused <button class="link" data-act="retry-paused">Retry paused writes</button>' : '') + '</p>' : '') +
    (lost && lost.n ? '<p class="lost">' + lost.n + (lost.n === 1 ? ' tap' : ' taps') + ' not saved: ' + esc(lost.reason) +
      '. Look at ' + (lost.n === 1 ? 'that stack' : 'those stacks') + ' again. <button class="link" data-act="lost-ok">Dismiss</button></p>' : '');
}
const netDiv = () => { const h = netInner(); return '<div class="net" id="net"' + (h ? '' : ' hidden') + '>' + h + '</div>'; };
function showNet() {
  const el = $('#net', view);
  if (!el) return;
  const h = netInner();
  if (el.innerHTML !== h) el.innerHTML = h;
  el.hidden = !h;
}
// A write the PC refused for good. The tab that sent it tells the others (the storage event), so
// the tab where the tap was made puts its card back.
function dropped(it, status, err) {
  if (it.kind === 'decide') { const l = recall(LOST, null); store(LOST, { n: ((l && l.n) || 0) + 1, reason: err }); }
  const d = { it, status, err, at: Date.now() + Math.random() };
  store(DROP, d);
  onDrop(d, true);
}
function onDrop(d, here) {
  const { it, status, err } = d;
  if (it.kind === 'undo' && status === 409) { if (!undoRefused(it.body.action_id, err) && here) toast('Not undone: ' + err); }
  else if (it.kind === 'decide') { decideRefused(it.body.action_id); showNet(); }
  else if (here) toast('Not saved: ' + err);
}
addEventListener('storage', e => {
  if (e.key === QKEY) { showNet(); if (!Q.busy && qRead().length) pump(); }
  else if (e.key === LOST) showNet();
  else if (e.key === DROP && e.newValue) { try { onDrop(JSON.parse(e.newValue), false); } catch (_) {} }
});
let progressT;
function saveProgress(finished) {
  if (!S.day) return;
  clearTimeout(progressT);
  const st = S.stacks[S.cursor], day = S.day.day, body = { pass: S.pass, cursor: st ? st.id : 0, finished: !!finished };
  if (st && typeof st.lead === 'number') body.lead = st.lead;
  progressT = setTimeout(() => send('PUT', '/m/api/day/' + dayPath(day) + '/progress', body, day), finished ? 0 : 600);
}
window.addEventListener('online', pump);
document.addEventListener('visibilitychange', () => { if (!document.hidden) pump(); });

/* ---------------------------------------------------------------- model */
const isPick = d => !!d && d.flag === 'pick';
// A RAW saved because its merge was kept: no flag, only the note, which tags it in Lightroom. It is settled.
const SOURCE_PREFIX = 'Merged into ';
const isSource = d => !!d && d.flag === 'none' && (d.note || '').startsWith(SOURCE_PREFIX);
const frameById = id => { for (const s of S.stacks) for (const f of s.frames) if (f.id === id) return f; return null; };
const leadOf = s => s.frames.find(f => f.id === s.lead) || s.frames[0];
const mergeName = s => s.merged.kind === 'pano' ? 'Pano' : 'HDR';
const mergeTag = s => mergeName(s) + ' · ' + (s.frames.length - 1);
function shown(s) {   // A merged card always represents the DNG, even after a source override.
  if (s.merged || s.frames.length === 1) return s.frames[0];
  return s.frames.find(f => isPick(S.dec[f.id])) || leadOf(s);
}
// A flag you set in Lightroom by hand (reported back by the plugin's catalog file). Flags the
// plugin set from the phone come back as by 'phone' and are already in S.dec.
// A reject flag rejects; a pick flag, or a star rating without a reject, means you have already
// been through the photo there.
function lrMark(f) {
  if (!f.lr) return null;
  if (f.lr.by === 'you' && f.lr.pick === -1) return 'reject';
  if (f.lr.by === 'you' && f.lr.pick === 1) return 'pick';
  if (f.lr.stars_by === 'you' && f.lr.rating > 0) return 'rated';
  return null;
}
const lrWord = f => ({ pick: 'Picked in Lightroom', reject: 'Rejected in Lightroom', rated: '★' + (f.lr && f.lr.rating) + ' in Lightroom' })[lrMark(f)];
const lrShort = f => ({ pick: 'Picked in LR', reject: 'Rejected in LR', rated: '★' + (f.lr && f.lr.rating) + ' in LR' })[lrMark(f)] || 'Kept as you set it';
function status(s) {
  const ds = s.frames.map(f => S.dec[f.id]);
  const kept = ds.find(isPick);
  if (kept) return { done: true, v: !s.merged && ds.some(d => isPick(d) && d.stars === 5) ? 'hero' : 'keep', src: 'phone' };
  if (ds.every(d => d && d.flag === 'reject')) return { done: true, v: 'reject', src: 'phone' };
  const lr = s.frames.map(lrMark);
  if (lr.includes('pick') || lr.includes('rated')) return { done: true, v: 'keep', src: 'lr', frame: s.frames.find(f => lrMark(f) === 'pick') || s.frames.find(f => lrMark(f) === 'rated') };
  if (lr.every(m => m === 'reject')) return { done: true, v: 'reject', src: 'lr' };
  if (ds.every(d => isSource(d) || (d && d.flag === 'reject'))) return { done: true, v: 'keep', src: 'phone' };   // its merge is in another stack
  return { done: false };
}
// How many of these changes disagree with a flag you set in Lightroom (that flag will win).
function lrClashes(changes) {   // only flags clash: Lightroom keeps a flag you set by hand
  return changes.filter(c => { const m = lrMark(frameById(c.id)); return (m === 'pick' || m === 'reject') && c.flag !== 'none' && m !== c.flag; }).length;
}
function lrRatedRejects(changes) {   // a reject lands on a rated photo; the stars stay
  return changes.filter(c => c.flag === 'reject' && lrMark(frameById(c.id)) === 'rated').length;
}
const clashNote = (n, rated) => (n ? ' · Lightroom keeps your own flag on ' + (n > 1 ? n + ' of them' : 'it') : '') +
  (rated ? ' · ' + (rated > 1 ? rated + ' had' : 'it had') + ' your stars in Lightroom' : '');
const firstOpen = (from = 0) => {
  const n = S.stacks.length;
  for (let k = 0; k < n; k++) { const i = (from + k) % n; if (!status(S.stacks[i]).done) return i; }
  return -1;
};
// One frame's decision for the marks on a photo: the phone's, else your Lightroom flag or stars.
function frameMark(f) {
  const d = S.dec[f.id], lrStars = (f.lr && f.lr.rating) || 0;
  if (d && d.flag === 'reject') return { v: 'reject', text: 'Rejected', stars: 0 };
  if (d && d.flag === 'pick') return { v: d.stars === 5 ? 'hero' : 'keep', text: d.stars === 5 ? 'Hero' : 'Kept', stars: d.stars || lrStars };
  const m = lrMark(f);
  if (m === 'reject') return { v: 'reject', text: 'Rejected in Lightroom', stars: 0 };
  if (m) return { v: 'keep', text: m === 'pick' ? 'Picked in Lightroom' : 'Rated in Lightroom', stars: lrStars };
  return null;
}
const starText = n => (n ? '★'.repeat(n) : '');
const doneCount = () => S.stacks.filter(s => status(s).done).length;
const lrDone = () => S.stacks.filter(s => status(s).src === 'lr').length;
function dayTitle(d) {
  if (!d.date) return d.folder;
  const [y, m, dd] = d.date.split('-').map(Number);
  return new Date(y, m - 1, dd).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
}

/* one action = one tap; saved to the server and to the undo history */
const decisionOf = c => ({ flag: c.flag, stars: c.flag === 'pick' ? (c.stars || null) : null, note: c.note || '', state: 'draft', outcome: null });
const sameDecision = (a, b) => (!a || a.flag === 'none' ? null : a.flag + '|' + (a.stars || '') + '|' + (a.note || '')) ===
  (!b || b.flag === 'none' ? null : b.flag + '|' + (b.stars || '') + '|' + (b.note || ''));
const copy = d => (d ? Object.assign({}, d) : null);
function act(label, changes, extra) {
  const before = changes.map(c => [c.id, copy(S.dec[c.id])]);
  for (const c of changes) S.dec[c.id] = decisionOf(c);
  S.edits++;
  const action_id = newId();
  const at = S.stacks[S.cursor];
  S.hist.push(Object.assign({ action_id, label, before, changes, day: S.day.day, cursor: S.cursor, stack: at ? at.id : null, pass: S.pass, screen: 'cull' }, extra || {}));
  send('POST', '/m/api/decide', { action_id, day: S.day.day, label, changes }, S.day.day);
}
S.undone = {};      // action_id -> history entry, for an undo the PC may refuse
S.hists = new Map(); // day -> its Undo history, kept for the session when you leave the day
const DAY_SCREENS = ['pre-grid', 'pre-card', 'cull', 'picker', 'focus', 'summary', 'grid', 'large'];
const histOf = day => (S.day && S.day.day === day ? S.hist : S.hists.get(day));
function undo(index = S.hist.length - 1) {
  if (!S.day || !DAY_SCREENS.includes(S.screen)) return;
  if (index < 0) return toast('Nothing to undo');
  const [h] = S.hist.splice(index, 1);
  const pre = inPre() ? S.screen : S.picker?.from;
  if (h.skip) {
    S.pre.marks.set(h.lead, true);
    S.picker = null;
    return preCard(S.day.stacks.find(s => s.lead === h.lead));
  }
  h.at = index;
  h.undoneFrom = h.before.map(([id]) => [id, copy(S.dec[id])]);
  for (const [id, d] of h.before) { if (d) S.dec[id] = d; else delete S.dec[id]; }
  S.edits++;
  S.undone[h.action_id] = h;
  send('POST', '/m/api/undo', { action_id: h.action_id }, h.day);
  S.pass = h.pass;
  S.picker = null;
  closeSheet();
  toast('Undone: ' + h.label);
  if (pre && h.rowLeads) {
    if (pre === 'pre-card') return preCard(S.day.stacks.find(s => s.lead === h.rowLeads[0]));
    S.screen = 'pre-grid';
    return draw();
  }
  if (h.screen === 'summary') { S.screen = 'summary'; return draw(); }
  const back = S.stacks.findIndex(s => s.id === h.stack);   // the same stack, wherever a search put it
  S.cursor = back >= 0 ? back : Math.min(h.cursor, S.stacks.length - 1);
  S.screen = 'cull';
  saveProgress();
  draw();
}
// The PC refused an undo (409: the tap already reached Lightroom), so it is still in force: put
// its decisions back, except on a frame decided again since, and the entry back in Undo.
function undoRefused(actionId, err) {
  const h = S.undone[actionId];
  if (!h) return false;
  delete S.undone[actionId];
  const list = histOf(h.day);
  if (list) list.splice(Math.min(h.at, list.length), 0, h);
  if (S.day && S.day.day === h.day) {
    S.edits++;
    const was = new Map(h.before);
    for (const [id, d] of h.undoneFrom) if (sameDecision(S.dec[id], was.get(id))) { if (d) S.dec[id] = d; else delete S.dec[id]; }
    if (DAY_SCREENS.includes(S.screen)) draw();
  }
  toast('Not undone: ' + err);
  return true;
}
// The PC refused a decide (a 4xx): the card goes back to what it was, unless decided again since.
function decideRefused(actionId) {
  const u = S.undone[actionId];
  delete S.undone[actionId];   // already undone here: the card shows what it was
  if (u) return;
  for (const list of [S.hist, ...S.hists.values()]) {
    const i = list.findIndex(h => h.action_id === actionId);
    if (i < 0) continue;
    const h = list.splice(i, 1)[0], was = new Map(h.before);
    if (!S.day || S.day.day !== h.day) return;   // that day shows the server's rows when it opens
    S.edits++;
    for (const c of h.changes) if (sameDecision(S.dec[c.id], decisionOf(c))) { const d = was.get(c.id); if (d) S.dec[c.id] = d; else delete S.dec[c.id]; }
    if (DAY_SCREENS.includes(S.screen)) draw();
    return;
  }
}
function commit(label, changes) {
  if (inPre() || S.picker?.from) return preDecide(label, changes, [S.stacks[S.cursor]]);
  act(label, changes);
  S.picker = null;
  closeSheet();
  toast(label + clashNote(lrClashes(changes), lrRatedRejects(changes)) + (changes.some(c => c.flag === 'pick') ? overNote() : ''), true);
  advance();
}
function advance() {
  const i = firstOpen(S.cursor + 1);
  if (i < 0) { S.screen = 'summary'; saveProgress(true); }
  else { S.cursor = i; S.screen = 'cull'; saveProgress(); }
  draw();
}
// rates: {frame id: stars} from the star row; a frame without one is kept unrated.
function keepFrames(s, keeps, rates, via) {
  rates = rates || {};
  const changes = keeps.map(f => ({ id: f.id, flag: 'pick', stars: rates[f.id] || null, note: '', via }));
  const others = s.frames.filter(f => !keeps.includes(f));
  const note = NOTE_PREFIX + keeps.map(f => stem(f.file)).join(', ');
  for (const f of others) changes.push({ id: f.id, flag: 'reject', note, via });
  const head = 'Kept ' + (keeps.length > 1 ? keeps.length + ' frames' : stem(keeps[0].file) + (rates[keeps[0].id] ? ' ' + starText(rates[keeps[0].id]) : ''));
  commit(others.length ? head + ' · ' + others.length + ' rejected with a note' : head, changes);
}
const sourcesSaved = n => n + ' source RAW' + (n === 1 ? '' : 's') + ' saved';
// Card shortcuts and tray saves share one change set and therefore one Undo.
function commitMerged(s, sel, rates, via) {
  const dng = s.frames[0], keepMerged = sel.has(dng.id), n = s.frames.length - 1;
  const changes = s.frames.map(f => {
    if (sel.has(f.id)) return { id: f.id, flag: 'pick', stars: rates[f.id] || null, note: '', via };
    if (keepMerged) return { id: f.id, flag: 'none', note: SOURCE_PREFIX + s.merged.file, via };
    const note = f === dng && sel.size ? 'Merged rejected · kept source RAW(s)' : '';
    return { id: f.id, flag: 'reject', note, via };
  });
  const stars = rates[dng.id] ? ' ' + starText(rates[dng.id]) : '';
  const label = !sel.size ? 'Rejected ' + mergeName(s) + ' + ' + n + ' RAWs'
    : keepMerged && sel.size === 1 ? 'Kept ' + mergeName(s) + stars + ' · ' + sourcesSaved(n)
    : 'Custom · kept ' + sel.size + ' of ' + s.frames.length + ' frames';
  commit(label, changes);
}
// Pressing the decision a stack already has takes it back: every frame goes to untagged and the
// card stays. A Lightroom flag is not ours to clear, and a star tap re-rates rather than untags.
function untag(s, a) {
  const st = status(s);
  const on = st.src === 'phone' && (a === 'reject' ? st.v === 'reject'
    : a === 'all' ? !s.merged && s.frames.every(f => isPick(S.dec[f.id]))
    : (s.merged || s.frames.length === 1) && isPick(S.dec[shown(s).id]));
  if (!on || inPre() || S.picker) return false;
  const label = 'Untagged ' + (s.frames.length > 1 ? 'all ' + s.frames.length : stem(s.frames[0].file));
  act(label, s.frames.map(f => ({ id: f.id, flag: 'none', note: '', via: 'card' })));
  saveProgress();
  toast(label, true);
  draw();
  return true;
}
function decide(a, stars) {   // stars: from the star row, keeping the photo with that rating
  const s = S.stacks[S.cursor];
  if (!s || (!stars && untag(s, a))) return;
  if (s.merged) {
    if (a === 'all') return;   // A is a burst shortcut. Source presets require an explicit save.
    const id = s.frames[0].id;
    if (s.merged.kind === 'pano' && a === 'keep') {
      const kept = panoKeepers(s), rates = Object.fromEntries(kept.map(f => [f.id,frameMark(f).stars]));
      return commitMerged(s, new Set([id,...kept.map(f => f.id)]), {...rates,[id]:stars}, 'card');
    }
    return commitMerged(s, new Set(a === 'keep' ? [id] : []), { [id]: stars }, 'card');
  }
  if (a === 'reject') {
    return commit(s.frames.length > 1 ? 'Rejected all ' + s.frames.length : 'Rejected ' + stem(s.frames[0].file),
      s.frames.map(f => ({ id: f.id, flag: 'reject', note: '', via: 'card' })));
  }
  if (a === 'all') {
    return commit('Kept all ' + s.frames.length + (s.kind === 'pano' ? ' · panorama' : s.kind === 'bracket' ? ' · bracket' : ''),
      s.frames.map(f => ({ id: f.id, flag: 'pick', note: '', via: 'card' })));
  }
  const f = shown(s);
  keepFrames(s, [f], stars ? { [f.id]: stars } : null, 'card');
}
// The star row: one tap keeps the photo with that rating (as in Thumbs). In the burst picker it
// rates the frame you are looking at, and ticks it.
const starRow = (rated, label) => '<div class="stars" role="group" aria-label="' + (label || 'Keep with stars') + '">' + [1, 2, 3, 4, 5].map(n =>
  '<button data-act="star" data-n="' + n + '" class="' + (n <= rated ? 'on' : '') + '" aria-label="' + n + ' star' + (n > 1 ? 's' : '') + '">' + IC.star + '</button>').join('') + '</div>';

/* ---------------------------------------------------------------- toast and sheet */
let toastT;
function toast(msg, withUndo) {
  const t = $('#toast');
  t.innerHTML = '<span>' + esc(msg) + '</span>' + (withUndo ? '<button data-act="undo">Undo</button>' : '');
  t.classList.add('show');
  clearTimeout(toastT);
  toastT = setTimeout(() => t.classList.remove('show'), 2800);
}
function closeSheet() { S.sheet = false; S.sendAll = null; const el = $('#sheet'); el.hidden = true; el.innerHTML = ''; }
function detailHTML(s, f) {
  const lead = leadOf(s), d = S.dec[f.id];
  const files = [f.file].concat(f.partners || []).join(' + ');
  const fromApp = ' from Culling Bay';
  const lines = [];
  if (!s.merged && s.frames.length > 1 && f.sharpness != null && lead.sharpness != null) {
    lines.push(f.id === lead.id ? 'The sharpest frame in its burst (measured ' + Math.round(f.sharpness) + ').'
      : 'Measured sharpness ' + Math.round(f.sharpness) + ', against ' + Math.round(lead.sharpness) + ' for ' + stem(lead.file) + ', the sharpest in this burst.');
  }
  if (f.badges.includes('Blown')) lines.push('Blown: ' + Math.round(f.blown_pct) + '% of the pixels are pure white.');
  if (f.badges.includes('Dark')) lines.push('Dark: mean brightness ' + Math.round(f.mean_lum) + ' of 255.');
  if (f.lr && (f.lr.pick || f.lr.rating)) {
    const bits = [];
    if (f.lr.pick) bits.push((f.lr.pick === 1 ? 'picked' : 'rejected') + (f.lr.by === 'you' ? ' by you' : fromApp));
    if (f.lr.rating) bits.push(f.lr.rating + ' star' + (f.lr.rating > 1 ? 's' : '') + (f.lr.stars_by === 'you' ? ' by you' : fromApp));
    lines.push('In Lightroom at the last sync: ' + bits.join(', ') + '.');
  }
  if (!s.merged && s.kind === 'bracket') lines.push('Looks like an exposure bracket: dark, normal and bright frames together. Keep all to merge it in Lightroom.');
  if (!s.merged && s.kind === 'pano') lines.push('The frames slide one way, like a panorama, so Keep all is suggested.');
  const head = '<p class="sh-id">' + esc(files) + '</p>' +
    (f.lens || f.place ? '<p class="sh-muted">' + esc([f.lens, f.place ? 'near ' + f.place : ''].filter(Boolean).join(' · ')) + '</p>' : '');
  const body = lines.map(l => '<p class="sh-why">' + esc(l) + '</p>').join('') +
    (d && d.note ? '<p class="sh-why">Lightroom note: ' + esc(d.note) + '</p>' : '') +
    (f.caption ? '<p class="sh-cap">“' + esc(f.caption) + '”</p>' : '') +
    '<button class="pb2 rail-action" data-act="details" data-id="' + f.id + '">Camera details, people, Find in Lightroom (I)</button>' +
    '<button class="pb2 rail-action" data-act="like" data-id="' + f.id + '" data-name="' + esc(stem(f.file)) + '">More like this: days with similar photos</button>';
  return { head, body };
}
$('#sheet').addEventListener('click', e => { if (e.target.id === 'sheet') closeSheet(); });

/* ---------------------------------------------------------------- photo boxes */
// Every large photo sits in a box sized to the photo's own shape, fitted into the space around
// it, so outlines, the status line and badges land on the photo, not on letterbox bars. Shapes
// are learned from any image of the frame that has loaded (thumbnails, prefetches).
const AR = {};
const IMG_CACHE = new Map();     // url -> decoded Image (LRU, kept alive so flips paint in 0 ms)
const IMG_CACHE_MAX = 48;
function noteAR(id, im) { if (im.naturalWidth && im.naturalHeight) AR[id] = im.naturalWidth / im.naturalHeight; }
function rememberImage(url, im) {
  if (!url || !im) return;
  if (IMG_CACHE.has(url)) IMG_CACHE.delete(url);
  IMG_CACHE.set(url, im);
  while (IMG_CACHE.size > IMG_CACHE_MAX) IMG_CACHE.delete(IMG_CACHE.keys().next().value);
}
function isViewDecoded(url) {
  const im = IMG_CACHE.get(url);
  return !!(im && im.complete && im.naturalWidth);
}
document.addEventListener('load', e => { const t = e.target; if (t.tagName === 'IMG' && t.dataset.fid) noteAR(t.dataset.fid, t); }, true);
function photo(f, inner) {
  const url = viewImage(f);
  const stack = S.stacks[S.cursor];
  const croppedPano = !!(stack && stack.merged?.pano?.crop && !panoFull.has(stack.lead) && f.id === stack.lead);
  const bg = !croppedPano && !isViewDecoded(url) ? ' style="background-image:url(\'' + thumbImage(f) + '\')"' : '';
  return '<div class="photo" data-fid="' + f.id + '"' + bg + '><img src="' + url + '" alt="' + esc(f.file) +
    '" decoding="async" draggable="false" data-fid="' + f.id + '">' + (inner || '') + '</div>';
}
const thumb = (f, cls) => '<img src="' + thumbImage(f) + '" alt="" data-fid="' + f.id + '"' + (cls ? ' class="' + cls + '"' : '') + ' loading="lazy">';
function fitPhoto(p) {
  const box = p.parentElement, W = box.clientWidth, H = box.clientHeight;
  const stack = S.stacks[S.cursor], crop = box.classList.contains('card') && stack?.merged?.pano?.crop;
  let ar = AR[p.dataset.fid] || 1.5;
  if (crop && !panoFull.has(stack.lead)) {
    const [x,y,w,h] = crop;
    ar *= w/h;
    p.style.overflow = 'hidden';
    Object.assign($('img',p).style, {position:'absolute',width:100/w+'%',height:100/h+'%',left:-x*100/w+'%',top:-y*100/h+'%'});
  }
  if (!W || !H) return;
  let w = W, h = W / ar;
  if (h > H) { h = H; w = H * ar; }
  p.style.width = Math.floor(w) + 'px';
  p.style.height = Math.floor(h) + 'px';
}
// timing (perf-client.js): on the cull card, how long from drawing it to its photo being ready,
// so a decision followed by a wait for the next photo shows up; and a day's first photo.
function bindPhotos(root, perfT) {
  let first = root.dataset.screen === 'cull' && perfT !== undefined;
  for (const p of root.querySelectorAll('.photo')) {
    const im = p.querySelector('img'), id = p.dataset.fid, timed = first;
    first = false;
    const ready = () => {
      noteAR(id, im); fitPhoto(p);
      p.style.backgroundImage = '';
      rememberImage(im.getAttribute('src'), im);
      if (timed && window.cbPerf) {
        const ms = performance.now() - perfT, waited = !preloaded;
        cbPerf.mark('card_photo', ms, { name: img(id, 'view'), detail: waited ? 'waited' : 'prefetched' });
        if (S.perfDay !== undefined) { cbPerf.mark('day_open', performance.now() - S.perfDay, { detail: S.day && S.day.day }); S.perfDay = undefined; }
      }
      if (timed && S.screen === 'cull') {
        schedulePrefetch(true);
        paintDarkroomAnalysis(im, p);
      } else if (S.screen === 'picker' && p.closest('#pk-main')) {
        paintDarkroomAnalysis(im, p);
      }
    };
    const preloaded = im.complete && im.naturalWidth;
    if (preloaded) ready(); else { im.addEventListener('load', ready, { once: true }); fitPhoto(p); }
  }
}
let bandResizeT;
window.addEventListener('resize', () => {
  for (const p of view.querySelectorAll('.photo')) fitPhoto(p);
  clearTimeout(bandResizeT);
  bandResizeT = setTimeout(() => { if ($('#band', view)) loadBand(); }, 120);
});
function loadShape(f, ms) {   // the photo's shape before its card is drawn, so it doesn't jump
  const id = f.id;
  if (AR[id]) return Promise.resolve();
  return new Promise(res => {
    const im = new Image(), t = setTimeout(res, ms);
    im.onload = () => { noteAR(id, im); clearTimeout(t); res(); };
    im.onerror = () => { clearTimeout(t); res(); };
    im.src = viewImage(f);
  });
}

// What a decided stack shows when you come back to it: a line on the photo, and its outline.
function stLine(s, st) {
  if (!st.done) return '';
  const n = s.frames.length, f = shown(s);
  let t, stars = 0;
  if (st.src === 'lr') {
    const m = frameMark(st.frame || f) || { text: 'Rejected in Lightroom', stars: 0 };
    t = st.v === 'reject' && n > 1 ? 'Rejected in Lightroom · all ' + n + ' frames' : m.text;
    stars = m.stars;
  } else if (s.merged) {
    if (st.v === 'reject') t = 'Rejected · merged + ' + (n - 1) + ' source RAWs';
    else if (isPick(S.dec[f.id]) && s.frames.slice(1).every(x => isSource(S.dec[x.id]))) {
      t = 'Kept ' + mergeName(s) + ' · ' + sourcesSaved(n - 1);
      stars = frameMark(f).stars;
    } else if (isPick(S.dec[f.id]) && s.frames.slice(1).every(x => S.dec[x.id]?.flag === 'reject')) {   // before 24 Dec 2026
      t = 'Kept ' + mergeName(s) + ' · ' + (n - 1) + ' source RAWs rejected';
      stars = frameMark(f).stars;
    } else t = 'Custom · kept ' + s.frames.filter(x => isPick(S.dec[x.id])).length + ' of ' + n + ' frames';
  } else if (st.v === 'reject') {
    t = n > 1 ? 'Rejected · all ' + n + ' frames' : 'Rejected';
  } else {
    const k = s.frames.filter(x => isPick(S.dec[x.id])).length;
    t = !k ? 'Merge source' + (n === 1 ? '' : 's')
      : n === 1 ? (st.v === 'hero' ? 'Hero' : 'Kept')
      : k === n ? 'Kept all ' + n + (s.kind === 'bracket' ? ' · bracket' : s.kind === 'pano' ? ' · panorama' : '')
      : k > 1 ? 'Kept ' + k + ' of ' + n + ' · ' + (n - k) + ' rejected'
      : 'Kept ' + stem(f.file) + ' · ' + (n - 1) + ' other' + (n > 2 ? 's' : '') + ' rejected';
    stars = (frameMark(f) || {}).stars || 0;
  }
  if (s.frames.some(x => S.dec[x.id] && S.dec[x.id].state === 'conflict')) t += ' · your Lightroom flag won';
  return '<div class="stline ' + st.v + '"><i>' + (st.v === 'reject' ? IC.x : IC.check) + '</i><span>' + esc(t) + '</span>' +
    (stars ? '<em>' + starText(stars) + '</em>' : '') + '</div>';
}

/* ---------------------------------------------------------------- views */
const top = (left, title, sub, right, subHtml) => {
  const appURL = S.day && window.cbShootAppURL?.(S.day.day);
  return '<div class="top">' + left + '<div class="t">' + esc(title) + (sub ? '<small>' + esc(sub) + '</small>' : subHtml ? '<small>' + subHtml + '</small>' : '') + '</div>' + (right || '<span class="sp"></span>') + '</div>' +
    (appURL ? '<a class="shoot-app-link" href="' + esc(appURL) + '">Open in Culling Bay</a>' : '') +
    netDiv();
};
const backBtn = (act, label) => '<button class="tbtn" data-act="' + act + '">' + IC.back + '<span>' + label + '</span></button>';

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
S.dayView = recall('cbm-dayview', 'date');
// The camera's AF point as a box on the photo: off unless you turn it on (the AF button on a card).
S.showAF = recall('cbm-show-af', false);
document.documentElement.classList.toggle('hide-af', !S.showAF);
S.hudMode = recall('cbm-hud', 'compact');   // 'off' | 'compact' | 'full'
S.showBlinkies = false;
S.wipeOn = false;
S.wipePct = 50;
S.loupeFace = null;
const EXIF_CACHE = new Map();
const FACES_CACHE = new Map();
let exifTimer = 0;
S.daySearch = '';
S.yearsOpen = null;   // set of open years; the newest starts open
const yearOf = d => d.day.slice(0, 4);
const town = p => (p ? p.split(', ').slice(0, 2).join(', ') : '');
const regionOf = p => { const parts = p.split(', '); return parts.length > 1 ? parts.slice(1).join(', ') : p; };
const lrCulled = d => !d.decided && !d.finished && d.stacks && d.lr_done >= d.stacks;

// A shoot under 48 hours old is marked as resting: a nudge to cull it with fresh eyes, never a block.
const resting = d => !d.decided && !d.finished && d.last_ts && Date.now() / 1000 - d.last_ts < 48 * 3600;
// Decisions a day has not sent to Lightroom yet (draft, or missing from the last sync); an older
// server without `unsent` gives decided minus sent (the iPhone's CullSendAllModel.unsent).
const unsentOf = d => (typeof d.unsent === 'number' ? d.unsent : Math.max(0, (d.decided || 0) - (d.sent || 0)));
function dayRow(d, hit) {   // hit: a search result for the day, {why, ids}
  if (!hit || typeof hit !== 'object') hit = null;
  const pct = d.frames ? Math.round(d.decided / d.frames * 100) : 0, unsent = unsentOf(d);
  // A day with decisions not sent never reads Sent or Synced, though an earlier send went.
  const tag = d.conflicts ? '<span class="tag warn">' + d.conflicts + ' conflict' + (d.conflicts > 1 ? 's' : '') + '</span>'
    : unsent && d.finished ? '<span class="tag unsent">Finished, not sent</span>'
    : unsent ? '<span class="tag">' + pct + '%</span>'
    : d.landed ? '<span class="tag quiet">Synced</span>'
    : d.sent_at ? '<span class="tag quiet">Sent</span>'
    : d.finished ? '<span class="tag quiet">Done</span>'
    : lrCulled(d) ? '<span class="tag quiet">In Lightroom</span>'
    : d.decided ? '<span class="tag">' + pct + '%</span>'
    : resting(d) ? '<span class="tag quiet" title="Shot in the last two days">Resting</span>' : '';
  const meta = [d.frames + ' frames', d.stacks + ' stacks'];
  if (d.lr_done && d.lr_done < d.stacks) meta.push(d.lr_done + ' done in Lightroom');
  if (d.open_stacks > 0 && !d.finished) meta.push(needDecision(d.open_stacks));
  if (!d.date) meta.push(d.day);
  // a search hit shows its matching photos first, topped up from the day's own
  const thumbs = hit && hit.ids.length ? hit.ids.concat(d.thumbs.filter(id => !hit.ids.includes(id))).slice(0, 3) : d.thumbs;
  return '<button class="day" data-act="open-day" data-day="' + esc(d.day) + '"><span class="mos">' +
    thumbs.map(id => '<img src="' + img(id, 'thumb') + '" alt="" loading="lazy">').join('') + '</span>' +
    '<span class="day-b"><b>' + esc(dayTitle(d)) + '</b><span>' + esc(meta.join(' · ')) +
      (unsent ? ' · <em class="unsent">' + unsent + ' unsent</em>' : '') + '</span>' +
    (d.place ? '<span class="place">' + esc(town(d.place)) + '</span>' : '') +
    (hit && hit.why ? '<span class="why">' + esc(hit.why) + '</span>'
      : d.summary ? '<span class="dsum">' + d.summary.split('\n').map(esc).join('<br>') + '</span>' : '') +
    (d.decided ? '<span class="day-bar"><i style="width:' + pct + '%"></i></span>' : '') + '</span>' + tag + '</button>';
}

const dayRows = list => '<div class="day-grid">' + list.map(d => dayRow(d)).join('') + '</div>';

function daysByDate(list, searching) {
  const years = [];
  for (const d of list) { const y = yearOf(d); if (!years.includes(y)) years.push(y); }
  if (!S.yearsOpen) S.yearsOpen = new Set(recall('cbm-years-open', years.slice(0, 1)));
  return years.map(y => {
    const days = list.filter(d => yearOf(d) === y), open = searching || S.yearsOpen.has(y);
    const frames = days.reduce((n, d) => n + d.frames, 0), done = days.filter(d => d.finished || lrCulled(d)).length;
    const head = '<button class="year" data-act="toggle-year" data-year="' + esc(y) + '" id="year-' + esc(y) + '" aria-expanded="' + open + '">' +
      '<b>' + esc(y) + '</b><span>' + days.length + ' day' + (days.length > 1 ? 's' : '') + ' · ' + frames.toLocaleString() + ' frames' + (done ? ' · ' + done + ' done' : '') + '</span><i>' + (open ? '−' : '+') + '</i></button>';
    if (!open) return head;
    const months = [];
    for (const d of days) { const m = d.date ? MONTHS[+d.date.slice(5, 7) - 1] : 'Other folders'; if (!months.includes(m)) months.push(m); }
    return head + months.map(m => {
      const md = days.filter(d => (d.date ? MONTHS[+d.date.slice(5, 7) - 1] : 'Other folders') === m);
      return '<p class="sec">' + m + ' · ' + md.length + '</p>' + dayRows(md);
    }).join('');
  }).join('');
}

function daysByPlace(list) {
  const placed = list.filter(d => d.place), regions = [];
  for (const d of placed) { const r = regionOf(d.place); if (!regions.includes(r)) regions.push(r); }
  const unplaced = list.length - placed.length;
  return regions.map(r => {
    const rd = placed.filter(d => regionOf(d.place) === r);
    return '<p class="sec">' + esc(r) + ' · ' + rd.length + '</p>' + dayRows(rd);
  }).join('') + '<p class="note">' + (placed.length ? '' : 'No locations yet. ') + unplaced + ' day' + (unplaced === 1 ? '' : 's') +
    ' without a location: GPS comes only from the Sony when it is paired with your phone, and from iPhone shots.</p>';
}

// On this day: unculled days from this week in earlier years, so the backlog comes back a few
// days at a time.
function onThisDay() {
  const now = new Date(), md = Date.UTC(2000, now.getMonth(), now.getDate()), year = 366 * 864e5;
  return S.days.filter(d => {
    if (!d.date || +d.date.slice(0, 4) >= now.getFullYear() || d.decided || d.finished || lrCulled(d)) return false;
    const diff = Math.abs(Date.UTC(2000, +d.date.slice(5, 7) - 1, +d.date.slice(8, 10)) - md);
    return Math.min(diff, year - diff) <= 3 * 864e5;
  }).slice(0, 4);
}
function dayListHTML() {
  if (S.like || S.daySearch.trim()) return resultsHTML();
  const going = S.days.filter(d => d.decided && !d.finished);
  const rest = S.days.filter(d => !(d.decided && !d.finished));
  const lane = onThisDay();
  return (going.length ? '<p class="sec">In progress</p>' + dayRows(going) : '') +
    (lane.length ? '<p class="sec">On this day · earlier years</p>' + dayRows(lane) : '') +
    (S.dayView === 'place' ? daysByPlace(rest) : daysByDate(rest, false));
}

/* ---------------------------------------------------------------- search */
// The box asks the server (review/search.py): words, places and dates, plus meaning from the
// captions and from the pictures. Results are days, each with its matching photos, which open
// first. More like this, from a photo's details, lists days with similar pictures.
S.found = null;   // the last search answered: {q, days: [{day, n, ids, match_ids, why}], photos, signals, notes}
S.like = null;    // {id, name, found} while showing More like this
let searchT = 0, searchSeq = 0;
function runSearch() {
  clearTimeout(searchT);
  const q = S.daySearch.trim();
  if (q) searchT = setTimeout(async () => {
    const seq = ++searchSeq;
    let r;
    try { r = await getJSON('/m/api/search?q=' + encodeURIComponent(q)); }
    catch (e) { r = { days: [], photos: 0, signals: [], notes: ['Search failed: ' + e.message] }; }
    if (seq !== searchSeq || S.daySearch.trim() !== q) return;
    S.found = Object.assign(r, { q });
    refreshDays();
  }, 280);
  refreshDays();
}
function refreshDays() {
  const el = $('#days-list');
  if (el) el.innerHTML = dayListHTML();
  const x = $('#search-x');
  if (x) x.hidden = !(S.daySearch || S.like);
}
const SIGNALS = { words: 'words', captions: 'captions', pictures: 'what’s in the pictures' };
const andList = a => (a.length > 1 ? a.slice(0, -1).join(', ') + ' and ' + a[a.length - 1] : a[0] || '');
function hitsHTML(found, head) {
  const byDay = {};
  for (const d of S.days) byDay[d.day] = d;
  const hits = found.days.filter(h => byDay[h.day]), n = hits.length;
  const sig = (found.signals || []).filter(x => SIGNALS[x]).map(x => SIGNALS[x]);
  return '<p class="rnote">' + head + (n ? n + ' day' + (n === 1 ? '' : 's') +
      (found.photos ? ' · ' + found.photos.toLocaleString() + ' photo' + (found.photos === 1 ? '' : 's') : '') +
      (sig.length ? ', by ' + andList(sig) : '') + '.' : 'No days match.') + '</p>' +
    (found.notes || []).map(t => '<p class="note">' + esc(t) + '</p>').join('') +
    '<div class="day-grid">' + hits.map(h => dayRow(byDay[h.day], h)).join('') + '</div>';
}
function resultsHTML() {
  if (S.like) {
    const head = '<b>More like this:</b> days with photos like ' + esc(S.like.name) + '. ';
    return S.like.found ? hitsHTML(S.like.found, head) : '<p class="rnote">' + head + 'Looking…</p>';
  }
  const f = S.found;
  if (!f) return '<p class="rnote">Searching…</p>';
  return (f.q !== S.daySearch.trim() ? '<p class="rnote">Searching…</p>' : '') + hitsHTML(f, '');
}
async function showLike(id, name) {
  closeSheet();
  S.like = { id, name, found: null };
  S.daySearch = ''; S.found = null;
  showDays();
  let r;
  try { r = await getJSON('/m/api/like/' + id); }
  catch (e) { r = { days: [], photos: 0, signals: [], notes: ['More like this failed: ' + e.message] }; }
  if (S.like && S.like.id === id) { S.like.found = r; refreshDays(); }
}
function clearSearch() {
  S.daySearch = ''; S.like = null; S.found = null;
  const i = $('#day-search');
  if (i) i.value = '';
  refreshDays();
}

function vDays() {
  if (!S.days) return top('<span class="sp"></span>', 'Culling Bay') + '<div class="empty-state">Loading days…</div>';
  const years = [];
  for (const d of S.days) { const y = yearOf(d); if (!years.includes(y)) years.push(y); }
  return '<div class="head"><h1>Days</h1><span>mycloud · Pictures · ' + S.days.length + ' days</span><span class="last-import" data-cb-last-import></span>' +
    '<a class="monitor-link" href="/">Monitor</a><a class="people-link" href="/m/gallery.html#/people">People ›</a><a class="plink" href="/m/practice.html">Practice ›</a><a class="glink" href="/m/gallery.html">Gallery ›</a></div>' +
    '<div class="cb-import" data-cb-import role="status" hidden></div>' +
    netDiv() +
    '<div class="dtools"><label class="sbox"><input class="search" id="day-search" type="search" placeholder="Search what, where, when" value="' + esc(S.daySearch) + '" autocomplete="off" enterkeyhint="search" aria-label="Search days">' +
    '<button class="sx" id="search-x" data-act="q-clear" aria-label="Clear the search"' + (S.daySearch || S.like ? '' : ' hidden') + '>×</button></label>' +
    '<div class="seg" role="tablist"><button data-act="day-view" data-v="date" aria-selected="' + (S.dayView !== 'place') + '">Date</button>' +
    '<button data-act="day-view" data-v="place" aria-selected="' + (S.dayView === 'place') + '">Place</button></div></div>' +
    sendAllRow() +
    (S.dayView !== 'place' ? '<div class="yearbar">' + years.map(y => '<button data-act="jump-year" data-year="' + esc(y) + '">' + esc(y) + '</button>').join('') + '</div>' : '') +
    '<div class="scroll" id="days-list">' + dayListHTML() + '</div>';
}

/* ---------------------------------------------------------------- Send all
   Send to Lightroom for many days at once (the iPhone's CullSendAllModel): every day with decisions
   not sent yet, the finished ones ticked and the rest listed unticked, then one POST /m/api/send.
   Like a day's own Send, it waits for the taps still saving first, so each day goes whole. */
const unsentDays = () => (S.days || []).filter(d => unsentOf(d) > 0);
function sendAllRow() {
  const n = unsentDays().length;
  return n ? '<button class="send-all" data-act="send-all"><b>Send to Lightroom</b><span>' + n + ' day' + (n === 1 ? '' : 's') +
    ' with decisions not sent yet</span><i>›</i></button>' : '';
}
function openSendAll() {
  const items = unsentDays().map(d => ({ d, n: unsentOf(d) }));
  S.sendAll = { finished: items.filter(x => x.d.finished), unfinished: items.filter(x => !x.d.finished),
    sel: new Set(items.filter(x => x.d.finished).map(x => x.d.day)), sending: false, sent: false, message: '' };
  drawSendAll();
}
function drawSendAll() {
  const A = S.sendAll, all = A.finished.concat(A.unfinished), el = $('#sheet');
  const n = all.filter(x => A.sel.has(x.d.day)).length, decisions = all.filter(x => A.sel.has(x.d.day)).reduce((t, x) => t + x.n, 0);
  const row = x => '<button class="sa-row" role="checkbox" aria-checked="' + A.sel.has(x.d.day) + '" data-act="sa-tick" data-day="' + esc(x.d.day) + '"' +
    (A.sending || A.sent ? ' disabled' : '') + '><i>' + IC.check + '</i><span><b>' + esc(dayTitle(x.d)) + '</b><small>' +
    esc([x.d.place && town(x.d.place), x.n + ' decision' + (x.n === 1 ? '' : 's'), x.d.open_stacks > 0 && !x.d.finished && needDecision(x.d.open_stacks)].filter(Boolean).join(' · ')) + '</small></span></button>';
  const every = n === all.length;
  el.innerHTML = '<div class="sheet send-sheet" role="dialog" aria-modal="true" aria-label="Send to Lightroom">' +
    '<div class="sa-head"><p class="sh-q">Send to Lightroom</p>' + (all.length && !A.sent ? '<button class="link" data-act="sa-all"' + (A.sending ? ' disabled' : '') + '>' + (every ? 'None' : 'All') + '</button>' : '') + '</div>' +
    (all.length ? '' : '<p class="sh-muted">Nothing is waiting to go to Lightroom.</p>') +
    (A.finished.length ? '<p class="sec">Finished</p>' + A.finished.map(row).join('') : '') +
    (A.unfinished.length ? '<p class="sec">Not finished yet</p>' + A.unfinished.map(row).join('') +
      '<p class="sh-muted">Their decisions so far can go too; tick them to send.</p>' : '') +
    '<p class="sa-msg' + (A.message && !A.sent ? ' warn' : '') + '" role="status">' + esc(A.message || (n ? decisions + ' decision' + (decisions === 1 ? '' : 's') + ' from ' + n + ' day' + (n === 1 ? '' : 's') : '')) + '</p>' +
    '<div class="sh-row">' + (A.sent ? '<button class="pb2 pri" data-act="close-sheet">Done</button>'
      : '<button class="pb2" data-act="close-sheet">Cancel</button><button class="pb2 pri" data-act="sa-send"' + (n && !A.sending ? '' : ' disabled') + '>' +
        (A.sending ? 'Sending…' : n ? 'Send ' + n + ' day' + (n === 1 ? '' : 's') + ' to Lightroom' : 'Pick the days to send') + '</button>') + '</div></div>';
  el.hidden = false;
  S.sheet = true;
}
// The answer to a failed Send, for a day or for many: 503 is the inbox share not being mounted.
const notSent = e => (e.status === 503 ? 'Not sent: the Lightroom inbox share is not mounted on the PC, so nothing was sent. Try again once it is.'
  : 'Not sent: ' + e.message);
async function sendAll() {
  const A = S.sendAll, days = A.finished.concat(A.unfinished).map(x => x.d.day).filter(d => A.sel.has(d));
  if (!days.length || A.sending) return;
  A.sending = true; A.message = ''; drawSendAll();
  try {
    if (!await drained(days)) { A.message = 'Decisions are still waiting to save for the selected days. Try sending again once they are saved.'; return; }
    const r = await writeNow('/m/api/send', { days });
    A.sent = true;
    A.message = r.queued ? 'Queued ' + r.queued + ' decision' + (r.queued === 1 ? '' : 's') + ' from ' + days.length + ' day' + (days.length === 1 ? '' : 's') +
      ' for Lightroom. On the Mac: Sync AI Cull Data.' : 'Nothing new to send.';
    refreshDayList();
  } catch (e) { A.message = notSent(e); }
  finally { A.sending = false; if (S.sendAll === A && S.sheet) drawSendAll(); }
}

function vLoading(msg) { return top(backBtn('days', 'Days'), 'Culling Bay') + '<div class="empty-state">' + esc(msg) + '</div>'; }

// The goal (the server's budget): a third of the day's stacks, at most 10 an hour of shooting, and
// `basis` says which set it. It is counted per stack, so a whole
// panorama or bracket is one. Stacks you kept in Lightroom count too. It is soft: going over
// shows in amber, and the review lists your kept stacks to trim.
const budgetOf = () => (S.day && S.day.budget ? S.day.budget.stacks : 0);
// `Goal 11: a third of 33 stacks`; a server from before 25 Nov has no basis.
const goalWhy = () => { const g = S.day.budget; return g.basis ? 'Goal ' + g.stacks + ': ' + g.basis : g.per_hour + ' stacks an hour of shooting (' + g.hours + ' h)'; };
const keptCount = () => S.stacks.filter(s => { const st = status(s); return st.done && st.v !== 'reject'; }).length;
function budgetBar() {
  const b = budgetOf();
  if (!b) return '';
  const n = keptCount(), over = n - b;
  return '<div class="budget' + (over > 0 ? ' over' : '') + '" id="budget" title="' + esc(goalWhy()) + '"><span>' +
    (over > 0 ? 'Kept ' + n + ' · ' + over + ' over ' + b : 'Kept ' + n + ' of ' + b) + '</span><span class="budget-bar"><i style="width:' + Math.min(100, n / b * 100).toFixed(1) + '%"></i></span></div>';
}
const overNote = () => { const b = budgetOf(), over = keptCount() - b; return b && over > 0 ? ' · ' + over + ' over this shoot’s ' + b : ''; };

function hdrDetails(hv) {
  const data = hv.inspection;
  if (!data) return '<span class="bd">' + esc(hv.summary) + '</span>';
  const percent = n => n > 0 && n < .1 ? '&lt;0.1%' : n.toFixed(1) + '%';
  const link = (region, title, value) => '<button class="hdr-jump" data-act="hdr-inspect" data-region="' + region + '"' +
    (data[region] ? '' : ' disabled') + '>' + title + '<b>' + value + (data[region] ? ' ›' : '') + '</b></button>';
  return '<details class="hdr-details"><summary class="hdr-val-' + esc(hv.verdict) + '">' +
    (hv.warning ? '<span class="warning">⚠</span> ' : '') + esc(hv.summary) + '</summary>' +
    link('highlights', 'Highlights', percent(data.recovered_pct) + ' recovered') +
    link('shadows', 'Shadows', data.shadow_pct >= .1 ? '~' + data.shadow_stops.toFixed(1) + ' stops' : 'Little gain') +
    link('motion', 'Protected', percent(data.protected_pct)) +
    (data.remaining_pct ? link('remaining', 'Unresolved', percent(data.remaining_pct)) : '') +
    (data.excluded_count ? '<small>Skipped for alignment · ' + Number(data.excluded_count) + '</small>' : '') + '</details>';
}

const panoFull = new Set();
let stopPano = null;
function panoKeepers(s) {
  return s.frames.slice(1).filter(f => ['hero','keep'].includes(frameMark(f)?.v));
}
function panoNote(s) {
  const n = s.frames.length - 1, k = panoKeepers(s).length, left = n - k;
  return '<div class="pano-note">Keep or rate saves the panorama' +
    (k ? ' and ' + k + ' selected RAW' + (k === 1 ? '' : 's') : '') +
    (left ? ' · Saves ' + left + (k ? ' other' : '') + ' source RAW' + (left === 1 ? '' : 's') + ', unflagged' : '') + '</div>';
}
function panoActions(s) {
  const p = s.merged.pano, busy = ['queued','running'].includes(p.job);
  const warning = p.weak.length ? p.weak.map(id => {
    const i = s.frames.findIndex(f => f.id === id);
    return '<button class="warn" data-act="weak-source" data-i="'+i+'">Weak match · Check RAW '+i+'</button>';
  }).join('') : '';
  const details = [p.used && p.used+' of '+(s.frames.length-1)+' RAWs used',p.projection,
    p.width && p.height && p.width+' × '+p.height,p.full && 'Full resolution'].filter(Boolean);
  const job = {queued:'Queued',running:'Rendering…',failed:'Retry render'}[p.job] || 'Re-stitch';
  return '<div class="pano-actions"><button class="merge-pill" data-act="pano-inspect">Inspect panorama</button>' +
    (p.crop ? '<button data-act="pano-crop">'+(panoFull.has(s.lead)?'Show crop':'Full canvas')+'</button>' : '') +
    warning + (p.retry ? '<button data-act="pano-render" '+(busy?'disabled':'')+'>'+job+'</button>' : '') +
    '<small>'+esc(details.join(' · '))+'</small>' +
    (p.fallback || p.job==='failed' ? '<small class="warn">'+
      (p.job==='failed'?'Render failed. Previous DNG kept.':'Backup stitcher used · Check coverage')+'</small>' : '') +
    '</div>';
}
function panoRender(s) {
  const p = s.merged.pano, dialog = document.createElement('dialog');
  dialog.className = 'pano-retry';
  dialog.setAttribute('aria-labelledby','retry-title');
  dialog.innerHTML = '<h2 id="retry-title">Re-stitch panorama</h2><p>Select at least 3 overlapping RAWs. This selection won’t change your keepers.</p><section>' +
    s.frames.slice(1).map(f => '<label><input type="checkbox" value="'+f.id+'" '+(p.included.includes(f.id)?'checked':'')+'>'+
      thumb(f)+esc(f.file)+(p.weak.includes(f.id)?'<small class="warn">Weak match</small>':'')+'</label>').join('') +
    '</section><label><input type="checkbox" name="full" '+(p.full?'checked':'')+'>Full resolution · slower, larger DNG</label>' +
    '<p role="status">A successful render replaces the staged DNG. Source files remain unchanged.</p>'+
    '<footer><button>Cancel</button><button class="submit">Queue render</button></footer>';
  document.body.append(dialog);
  const go = $('.submit',dialog), cancel = $('footer button',dialog);
  const selected = () => [...dialog.querySelectorAll('section input:checked')].map(e => +e.value);
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  dialog.onchange = () => { go.disabled = selected().length<3; };
  go.onclick = async () => {
    go.disabled = cancel.disabled = true;
    dialog.oncancel = e => e.preventDefault();
    dialog.onchange = null;
    for (const input of dialog.querySelectorAll('input')) input.disabled = true;
    const r = await write('POST','/m/api/pano/'+s.lead,{revision:p.revision,included:selected(),full:$('[name=full]',dialog).checked});
    if (!r?.ok) {
      $('[role=status]',dialog).textContent = r ? await errorOf(r) : 'Could not confirm. Reopen the day to check.';
      cancel.disabled = false;
      cancel.textContent = 'Close';
      dialog.oncancel = null;
      return;
    }
    dialog.close();
    p.job = 'queued';
    if (S.stacks[S.cursor]===s) draw();
  };
  dialog.showModal();
}
let pollTimer;
function watchPano(s) {
  const p = s?.merged?.pano;
  if (!['running','queued'].includes(p?.job)) return;
  const current = () => S.screen==='cull' && S.stacks[S.cursor]===s;
  pollTimer = setTimeout(async () => {
    try {
      const {state} = await getJSON('/m/api/pano/'+s.lead);
      if (!current()) return;
      if (state===p.job) { watchPano(s); return; }
      if (state==='done') {
        const body = await getJSON('/m/api/day/'+dayPath(S.day.day));
        const updated = body.stacks.find(x => x.lead===s.lead);
        if (!current()) return;
        if (!updated?.merged?.pano) { toast('Panorama moved. Reopen the day.'); return; }
        s.merged = updated.merged;
        s.frames[0] = updated.frames[0];
        delete AR[s.lead];
        toast('New panorama ready');
      } else p.job = state;
      draw();
    } catch { if (current()) watchPano(s); }
  }, 8000);
}
function panoFocus(s,p) {
  return top(backBtn('close-focus','Back'),esc(stem(s.merged.file)),p.width+' × '+p.height) +
    '<div class="fz pano-focus" id="fz"><div class="pano-plane"><img alt=""><svg aria-hidden="true"></svg></div></div>'+
    '<button class="pano-locator" aria-label="Move around the panorama"><img alt=""><span></span></button>'+
    '<div class="pano-status" role="status">Loading detail…</div>'+
    '<div class="pano-tools"><button data-tool="fit">Fit</button><button data-tool="actual">1:1</button>'+
    (p.seams.length ? '<button data-tool="seams" aria-pressed="false">Seams</button><button data-tool="next">Next seam ›</button>' :
      '<small>Seams unavailable for this render</small>')+'</div>'+
    (S.focus.ret==='cull'?panoNote(s)+'<div class="foot"><button class="pb2" data-act="reject">Reject all '+s.frames.length+
    '</button><button class="pb2 pri" data-act="keep">Keep panorama</button></div>':'');
}

/* ---------------------------------------------------------------- optional likely-rejects pass
   S.day.stacks is always in shot order. Only the normal pass (S.stacks) can
   be reordered by a search or by scene rank. Stack IDs index the day response. */
const scored = () => S.day?.precull?.scored === true && !window.cbPhone;
const inPre = () => S.screen === 'pre-grid' || S.screen === 'pre-card';
const marked = s => !status(s).done && (S.pre.marks.get(s.lead) ?? s.likely_reject);
const pending = () => S.day.stacks.filter(marked);
const closest = s => scored() && s.closest != null && s.closest !== s.id ? S.day.stacks[s.closest] : null;
function scenes(stacks) {
  const groups = [];
  for (const s of stacks) {
    if (!groups.length || groups.at(-1)[0].scene !== s.scene) groups.push([]);
    groups.at(-1).push(s);
  }
  return groups;
}
function bestFirst(stacks) {
  const best = g => g.reduce((rank, s) => Math.min(rank, s.rank ?? Infinity), Infinity);
  return scenes(stacks).sort((a, b) => best(a) - best(b)).flat();
}
function preRows() {
  const rows = [];
  for (const group of scenes(S.day.stacks)) {
    if (group.length === 1 && rows.at(-1)?.lone) rows.at(-1).items.push(group[0]);
    else rows.push({ lone: group.length === 1, items: [...group] });
  }
  return rows.filter(r => r.items.some(s => s.likely_reject));
}
function preTools() {
  // A temporary grid over the picker or focus check must not reorder its underlying frames.
  if (!scored() || (S.screen === 'grid' && !['cull', 'summary'].includes(S.gridFrom))) return '';
  const launch = S.day.stacks.some(s => s.likely_reject)
    ? '<button class="pc-btn" data-act="pre-grid">Likely rejects · ' + pending().length + '</button>' : '';
  const order = S.matches ? '' : '<div class="seg"><button data-act="shot-order" aria-pressed="' + !S.best + '">Shot order</button>' +
    '<button data-act="best-order" aria-pressed="' + S.best + '">Best scenes first</button></div>';
  return '<div class="pc-tools">' + launch + order + '</div>';
}
function preHeader(cards) {
  const n = pending().length;
  return top(backBtn('pre-exit', firstOpen() < 0 ? 'Review' : 'Cull'), 'Likely rejects', dayTitle(S.day) + ' · ' + n + ' left',
    '<div class="seg"><button data-act="pre-grid" aria-pressed="' + !cards + '">Grid</button>' +
    '<button data-act="pre-cards" aria-pressed="' + cards + '"' + (!n && !cards ? ' disabled' : '') + '>Cards</button></div>');
}
const frameLink = s => s.merged ? 'Open sources' : 'Open burst · ' + s.frames.length;
function preRationale(s) {
  const f = shown(s), parts = [];
  const total = S.day?.stacks?.length || 0;
  if (s.rank != null && total > 1) {
    const pct = Math.max(1, Math.round((1 - s.rank / total) * 100));
    parts.push('Rank ' + (s.rank + 1) + '/' + total + (pct <= 20 ? ' · Bottom ' + pct + '%' : ''));
  }
  if (f.badges?.length) parts.push(f.badges.join(' · '));
  if (f.sharpness != null && f.sharpness < 45) parts.push('Soft (' + Math.round(f.sharpness) + ')');
  return parts.join(' · ');
}
function preTile(s, side = '') {
  const f = shown(s), st = status(s), on = !side && marked(s), multi = s.frames.length > 1;
  const label = st.done ? st.v === 'reject' ? 'Rejected' : 'Kept' : '';
  const open = ' data-id="' + s.id + '"';
  const toggle = side || st.done ? 'data-act="pre-inspect"' : 'data-act="pre-mark" aria-pressed="' + on + '"';
  const action = side || st.done ? 'Open' : on ? 'Spare' : 'Mark';
  const why = preRationale(s);
  return '<div class="pc-tile' + (side ? ' outside' : '') + (st.done ? ' st-' + st.v : '') + '">' +
    '<button class="pc-pic" ' + toggle + open + (why ? ' title="' + esc(why) + '"' : '') + ' aria-label="' + esc(action + ' ' + f.file + (side ? ', ' + side : '')) + '">' +
    thumb(f) + (on ? '<b>' + IC.x + '</b>' : '') + (why && !side ? '<span class="pc-why">' + esc(why) + '</span>' : '') + '</button>' +
    '<div class="pc-caption"><span>' + esc([side, label, stem(f.file)].filter(Boolean).join(' · ')) + '</span>' +
    (!side && !st.done ? '<button class="pc-link" data-act="' + (multi ? 'pre-picker' : 'pre-open') + '"' + open + '>' +
      (multi ? frameLink(s) : 'Open') + '</button>' : '') + '</div></div>';
}
// A row can be undone after later rows, but never over a newer decision on any of its frames.
function rowUndo(items) {
  const leads = new Set(items.map(s => s.lead));
  const i = S.hist.findLastIndex(h => h.rowLeads?.some(id => leads.has(id)));
  if (i < 0) return -1;
  const h = S.hist[i], ids = new Set(h.changes.map(c => c.id));
  if (!h.rowLeads.every(id => leads.has(id)) || h.changes.some(c => !sameDecision(S.dec[c.id], decisionOf(c)))) return -1;
  return S.hist.slice(i + 1).some(later => later.changes?.some(c => ids.has(c.id))) ? -1 : i;
}
function preRow({ lone, items }) {
  const day = S.day.stacks, key = items[0].id, last = items.at(-1).id;
  const targets = items.filter(marked), undoAt = rowUndo(items);
  const hot = i => i >= key && i <= last && (day[i].likely_reject || marked(day[i]));
  const near = i => hot(i) || hot(i - 1) || hot(i + 1);
  const fold = items.some(s => !near(s.id)), all = !fold || S.pre.expanded.has(key);
  const attr = ' data-row="' + key + '"', expand = ' data-act="pre-expand"' + attr;
  const name = lone ? (items.length === 1 ? 'Single shot' : 'Unrelated shots') : 'Same scene';
  const frames = items.flatMap(s => s.frames), firstFile = stem(frames[0].file);
  const range = firstFile + (frames.length > 1 ? ' – ' + stem(frames.at(-1).file) : '');
  let tiles = '', skip = 0;
  function gap() {
    if (skip) tiles += '<button class="pc-gap"' + expand + ' aria-label="Show ' + skip + ' more">+' + skip + '</button>';
    skip = 0;
  }
  if (key && (all || hot(key))) tiles += preTile(day[key - 1], 'Before');
  for (const s of items) {
    if (all || near(s.id)) { gap(); tiles += preTile(s); }
    else skip++;
  }
  gap();
  if (day[last + 1] && (all || hot(last))) tiles += preTile(day[last + 1], 'After');
  return '<section class="pc-row"' + attr + '><header><strong>' + name + '</strong><span>' +
    frames.length + (frames.length === 1 ? ' frame' : ' frames') + ' · ' + esc(range) + '</span>' +
    (fold ? '<button class="pc-link"' + expand + '>' + (all ? 'Show less' : 'Show all ' + items.length) + '</button>' : '') +
    '<div class="pc-actions">' + (undoAt < 0 ? '' : '<button class="pc-btn" data-act="pre-undo"' + attr + '>Undo</button>') +
    '<button class="pc-btn reject" data-act="pre-reject-row"' + attr + (targets.length ? '>Reject ' + targets.length : ' disabled>None marked') +
    '</button></div></header><div class="pc-tiles">' + tiles + '</div></section>';
}
function vPreGrid() {
  return preHeader(false) + '<div class="scroll pc-grid"><p>Click a photo to mark or spare it. Reject covers every frame in each marked stack.</p>' +
    (pending().length ? '' : '<p>No likely rejects left. <button class="pc-link" data-act="pre-exit">' +
      (firstOpen() < 0 ? 'Review the day' : 'Continue culling') + '</button></p>') + preRows().map(preRow).join('') + '</div>';
}
function preFigure(s, label, current = false, emptyText = 'No photo') {
  const f = s && shown(s), st = s && status(s);
  const why = current && s ? preRationale(s) : '';
  return '<figure class="' + (current ? 'pc-current' : !f ? 'pc-empty' : '') + '"><figcaption><strong>' + label + '</strong>' +
    (f ? ' · ' + esc(stem(f.file)) + (st.done ? st.v === 'reject' ? ' · Rejected' : ' · Kept' : '') : '') + '</figcaption>' +
    (f ? '<button class="pc-image" data-act="pre-inspect" data-id="' + s.id + '"><img src="' + viewImage(f) + '" alt="' + esc(f.file) + '">' +
      (why ? '<span class="pc-reason">' + esc(why) + '</span>' : '') + '</button>'
      : '<div class="pc-image pc-image-empty">' + esc(emptyText) + '</div>') + '</figure>';
}
function vPreCard() {
  const day = S.day.stacks, s = S.stacks[S.cursor], i = s.id, near = closest(s);
  const extra = near && Math.abs(near.id - i) > 1, multi = s.frames.length > 1;
  const off = status(s).done ? ' disabled' : '';
  const leftList = pending(), posIdx = leftList.indexOf(s);
  const posText = posIdx >= 0 ? (posIdx + 1) + ' of ' + leftList.length + ' left' : leftList.length + ' left';
  return preHeader(true) + '<div class="pc-trio' + (extra ? ' four' : '') + '">' +
    preFigure(day[i - 1], 'Before', false, 'Start of shoot') + preFigure(s, marked(s) ? 'Likely reject' : 'This stack', true) +
    preFigure(day[i + 1], 'After', false, 'End of shoot') + (extra ? preFigure(near, 'Closest look-alike') : '') + '</div>' +
    '<div class="pc-controls"><div class="pc-nav"><button class="pc-btn" data-act="pre-prev" aria-label="Previous flagged stack">←</button>' +
    '<span class="pc-counter">' + esc(posText) + '</span>' +
    '<button class="pc-btn" data-act="pre-next" aria-label="Next flagged stack">→</button>' +
    (multi ? '<button class="pc-link" data-act="pre-picker" data-id="' + i + '">' + frameLink(s) + '</button>' : '') +
    (near ? '<button class="pc-link" data-act="compare-near">Compare (C)</button>' : '') +
    '<span class="pc-keys">X reject · P / 1–5 keep · Z focus · Space not sure · I details</span>' +
    '</div><div class="pc-actions"><button class="pc-btn reject" data-act="pre-reject"' + off + '>Reject' + (multi ? ' all ' + s.frames.length : '') + '</button>' +
    '<button class="pc-btn" data-act="undo"' + (S.hist.length ? '' : ' disabled') + '>Undo</button>' +
    '<button class="pc-btn" data-act="pre-skip"' + (marked(s) ? '' : ' disabled') + '>Not sure</button>' +
    '<button class="pc-btn keep" data-act="pre-keep"' + off + '>Keep</button></div></div>';
}
function preCard(s) {
  if (!s) { S.screen = 'pre-grid'; return draw(); }
  S.cursor = S.stacks.indexOf(s);
  S.screen = 'pre-card';
  draw();
}
function preStep(dir) {
  const list = pending(), at = S.stacks[S.cursor].id;
  preCard(dir > 0 ? list.find(s => s.id > at) || list[0] : list.findLast(s => s.id < at) || list.at(-1));
}
function preDecide(label, changes, targets) {
  if (changes.length > 500) return toast('The limit is 500 frames per action. Spare some stacks and reject in smaller groups.');
  const grid = S.screen === 'pre-grid' || S.picker?.from === 'pre-grid';
  if (targets.some(s => status(s).done)) return;
  act(label, changes.map(c => ({ ...c, via: 'precull' })), {
    rowLeads: targets.map(s => s.lead), stack: targets[0].id
  });
  S.picker = null;
  if (grid) { S.screen = 'pre-grid'; draw(); }
  else preStep(1);
  toast(label + clashNote(lrClashes(changes), lrRatedRejects(changes)), true);
}
function preAction(a, data = {}) {
  const s = S.stacks[S.cursor], t = S.day.stacks[+data.id], key = +data.row;
  switch (a) {
    case 'pre-exit': {
      S.hist = S.hist.filter(h => !h.skip);
      const i = firstOpen(S.pre.resume);
      S.screen = i < 0 ? 'summary' : 'cull';
      if (i >= 0) S.cursor = i;
      saveProgress(i < 0);
      return draw();
    }
    case 'pre-grid':
      if (!inPre()) {
        // Do not let a late review refresh replace the day behind the marked tiles.
        refreshSeq++;
        S.pre.resume = S.cursor;
        S.gridFrom = null;
      }
      S.screen = 'pre-grid';
      return draw();
    case 'pre-expand':
      if (S.pre.expanded.has(key)) S.pre.expanded.delete(key); else S.pre.expanded.add(key);
      return draw();
    case 'pre-mark':
      if (!status(t).done) S.pre.marks.set(t.lead, !marked(t));
      return draw();
    case 'pre-undo': case 'pre-reject-row': {
      const { items } = preRows().find(r => r.items[0].id === key);
      if (a === 'pre-undo') return undo(rowUndo(items));
      const targets = items.filter(marked), frames = targets.flatMap(x => x.frames);
      if (targets.length) preDecide('Rejected ' + frames.length + (frames.length === 1 ? ' frame' : ' frames'),
        frames.map(f => ({ id: f.id, flag: 'reject' })), targets);
      return;
    }
    case 'pre-open': return preCard(t);
    case 'pre-cards': return preCard(marked(s) ? s : pending()[0]);
    case 'pre-next': return preStep(1);
    case 'pre-prev': return preStep(-1);
    case 'pre-inspect': return inspectStacks(t);
    case 'pre-picker':
      if (status(t).done) return inspectStacks(t);
      S.cursor = S.stacks.indexOf(t);
      return openPicker(true);
    case 'pre-skip':
      if (!marked(s)) return;
      S.hist.push({ skip: true, stack: s.id, lead: s.lead });
      S.pre.marks.set(s.lead, false);
      toast('Left for the normal pass', true);
      return preStep(1);
    case 'pre-keep':
    case 'pre-reject':
      if (status(s).done) return;
      if (a === 'pre-keep' && isBurst()) return openPicker(true);
      return decide(a === 'pre-keep' ? 'keep' : 'reject');
  }
}
// Synchronized Compare (C) & Survey (N) modes (DAN-521) + actionable side-by-side compare (DAN-520)
function inspectStacks(s, other) {
  if (other) return openCompare({ mode: 'stacks', leftStack: s, rightStack: other });
  const dialog = document.createElement('dialog');
  dialog.className = 'pc-dialog';
  dialog.setAttribute('aria-label', 'Inspect frames');
  const frames = s.frames;
  let i = frames.indexOf(shown(s));
  const image = f => '<figure><img src="' + viewImage(f) + '" alt="' + esc(f.file) + '"><figcaption>' + esc(f.file) + '</figcaption></figure>';
  dialog.innerHTML = '<header><strong>Inspect frames</strong><button class="pc-btn">Close</button></header>' +
    '<div class="pc-pair"></div><div class="pc-nav"></div>';
  $('header button', dialog).onclick = () => dialog.close();
  const nav = $('.pc-nav', dialog);
  function render() {
    $('.pc-pair', dialog).innerHTML = image(frames[i]);
    if (frames.length > 1) {
      nav.innerHTML = '<button class="pc-btn">Previous</button>' + (i + 1) + ' of ' + frames.length + '<button class="pc-btn">Next</button>';
      nav.firstChild.onclick = () => step(-1);
      nav.lastChild.onclick = () => step(1);
    }
  }
  function step(d) { i = (i + frames.length + d) % frames.length; render(); }
  dialog.onkeydown = e => {
    if (['ArrowLeft', 'ArrowRight'].includes(e.key)) { e.preventDefault(); step(e.key === 'ArrowLeft' ? -1 : 1); }
  };
  dialog.onclose = () => dialog.remove();
  render();
  document.body.append(dialog);
  dialog.showModal();
}

function defaultCompareConfig() {
  const s = S.stacks[S.cursor];
  if (!s) return null;
  if (s.merged?.kind === 'hdr') {
    const baseId = s.merged.hdr_value?.base_id || s.frames[1]?.id;
    const baseFrame = s.frames.find(x => x.id === baseId);
    if (baseFrame) return { mode: 'hdr', stack: s, leftFrame: s.frames[0], rightFrame: baseFrame };
  }
  if (s.frames.length > 1 && !s.merged) {
    const lead = shown(s), cand = s.frames.find(x => x.id !== lead.id) || s.frames[1];
    return { mode: 'burst', stack: s, leftFrame: lead, rightFrame: cand };
  }
  const near = closest(s) || S.stacks[S.cursor + 1] || S.stacks[S.cursor - 1];
  if (near) return { mode: 'stacks', leftStack: s, rightStack: near };
  return null;
}

function openCompare(cfg) {
  if (!cfg) return toast('Nothing to compare alongside this frame');
  const d = document.createElement('dialog');
  d.className = 'cs-modal pc-dialog';
  d.setAttribute('aria-label', 'Compare side by side');
  let left = cfg.mode === 'stacks' ? shown(cfg.leftStack) : cfg.leftFrame;
  let right = cfg.mode === 'stacks' ? shown(cfg.rightStack) : cfg.rightFrame;
  let leftStack = cfg.leftStack || cfg.stack, rightStack = cfg.rightStack || cfg.stack;
  let zoom = 1, panX = 0, panY = 0, locked = true;
  let panR = { x: 0, y: 0 };

  const sharpText = (f, other) => {
    if (f.sharpness == null) return '';
    const best = other.sharpness != null && f.sharpness >= other.sharpness;
    const delta = other.sharpness > 0 && !best ? ' (' + Math.round((f.sharpness - other.sharpness) / other.sharpness * 100) + '%)' : best && other.sharpness != null ? ' · Best' : '';
    return '<span class="cs-badge' + (best ? ' best' : '') + '">Sharp ' + Math.round(f.sharpness) + delta + '</span>';
  };
  const applyTransform = () => {
    const lImg = $('.cs-l img', d), rImg = $('.cs-r img', d);
    if (lImg) lImg.style.transform = 'translate(' + panX + 'px,' + panY + 'px) scale(' + zoom + ')';
    if (rImg) rImg.style.transform = 'translate(' + (locked ? panX : panR.x) + 'px,' + (locked ? panY : panR.y) + 'px) scale(' + zoom + ')';
    const lbl = $('.cs-zlbl', d);
    if (lbl) lbl.textContent = zoom <= 1.02 ? 'Fit' : Math.round(zoom * 100) + '%';
    const rng = $('.cs-zrange', d);
    if (rng) rng.value = String(Math.round(zoom * 100));
  };
  const render = () => {
    const burstNav = cfg.mode === 'burst' && cfg.stack.frames.length > 2
      ? '<button type="button" class="pc-btn" data-c="prev-r">‹ Cand</button><button type="button" class="pc-btn" data-c="next-r">Cand ›</button>' : '';
    d.innerHTML =
      '<header class="cs-head"><strong>Compare (C)</strong>' +
      '<div class="cs-ctrl"><label class="cs-zoom">Zoom <input class="cs-zrange" type="range" min="100" max="320" value="' + Math.round(zoom * 100) + '"><span class="cs-zlbl">' + (zoom <= 1.02 ? 'Fit' : Math.round(zoom * 100) + '%') + '</span></label>' +
      '<button type="button" class="pc-btn" data-c="lock" aria-pressed="' + locked + '">' + (locked ? 'Pan locked' : 'Pan unlocked') + '</button>' +
      '<button type="button" class="pc-btn" data-c="swap">Swap (S)</button>' + burstNav +
      '<button type="button" class="pc-btn" data-c="close">Close</button></div></header>' +
      '<div class="cs-pair">' +
        '<div class="cs-card cs-l"><div class="cs-vp"><img src="' + viewImage(left) + '" alt="' + esc(left.file) + '" draggable="false"></div>' +
          '<div class="cs-meta"><span><b>Select · ' + esc(stem(left.file)) + '</b>' + (left.badges?.length ? ' · ' + esc(left.badges.join(', ')) : '') + '</span>' + sharpText(left, right) + '</div>' +
          '<div class="cs-acts"><button type="button" class="pc-btn keep" data-c="pick-l">✓ Pick Left (1)</button><button type="button" class="pc-btn reject" data-c="rej-l">✕ Reject</button></div></div>' +
        '<div class="cs-card cs-r"><div class="cs-vp"><img src="' + viewImage(right) + '" alt="' + esc(right.file) + '" draggable="false"></div>' +
          '<div class="cs-meta"><span><b>Candidate · ' + esc(stem(right.file)) + '</b>' + (right.badges?.length ? ' · ' + esc(right.badges.join(', ')) : '') + '</span>' + sharpText(right, left) + '</div>' +
          '<div class="cs-acts"><button type="button" class="pc-btn keep" data-c="pick-r">✓ Pick Right (2)</button><button type="button" class="pc-btn reject" data-c="rej-r">✕ Reject (X)</button></div></div>' +
      '</div>';
    applyTransform();
  };
  const stepCandidate = dir => {
    if (cfg.mode !== 'burst') return;
    const pool = cfg.stack.frames.filter(f => f.id !== left.id);
    if (!pool.length) return;
    const idx = Math.max(0, pool.findIndex(f => f.id === right.id));
    right = pool[(idx + pool.length + dir) % pool.length];
    render();
  };
  const commitPick = side => {
    const winF = side === 'l' ? left : right, loseF = side === 'l' ? right : left;
    const winS = side === 'l' ? leftStack : rightStack, loseS = side === 'l' ? rightStack : leftStack;
    d.close();
    if (cfg.mode === 'burst') {
      keepFrames(cfg.stack, [winF], {}, 'compare');
    } else if (cfg.mode === 'hdr') {
      if (winF.id === cfg.stack.frames[0].id) decide('keep');
      else commitMerged(cfg.stack, new Set([winF.id]), {}, 'compare');
    } else {
      const changes = [
        ...winS.frames.map(x => ({ id: x.id, flag: x.id === winF.id ? 'pick' : 'reject', note: '', via: 'compare' })),
        ...loseS.frames.map(x => ({ id: x.id, flag: 'reject', note: NOTE_PREFIX + stem(winF.file), via: 'compare' })),
      ];
      act('Kept ' + stem(winF.file) + ' over ' + stem(loseF.file), changes);
      toast('Kept ' + stem(winF.file) + ' · rejected ' + stem(loseF.file), true);
      if (S.screen === 'pre-card') preStep(1); else draw();
    }
  };
  const commitReject = side => {
    const f = side === 'l' ? left : right, st = side === 'l' ? leftStack : rightStack;
    if (cfg.mode === 'burst') {
      act('Rejected ' + stem(f.file), [{ id: f.id, flag: 'reject', note: '', via: 'compare' }]);
      toast('Rejected ' + stem(f.file), true);
      stepCandidate(1);
    } else {
      act('Rejected ' + stem(f.file), st.frames.map(x => ({ id: x.id, flag: 'reject', note: '', via: 'compare' })));
      toast('Rejected ' + stem(f.file), true);
      d.close();
      if (S.screen === 'pre-card') preStep(1); else draw();
    }
  };
  d.addEventListener('input', e => {
    if (!e.target.classList.contains('cs-zrange')) return;
    zoom = Number(e.target.value) / 100;
    if (zoom <= 1.02) { zoom = 1; panX = panY = panR.x = panR.y = 0; }
    applyTransform();
  });
  d.addEventListener('wheel', e => {
    if (!e.target.closest('.cs-vp')) return;
    e.preventDefault();
    zoom = Math.max(1, Math.min(3.5, zoom * Math.exp(-e.deltaY * 0.002)));
    if (zoom <= 1.02) { zoom = 1; panX = panY = panR.x = panR.y = 0; }
    applyTransform();
  }, { passive: false });
  let drag = null;
  d.addEventListener('pointerdown', e => {
    const vp = e.target.closest('.cs-vp');
    if (!vp || e.button !== 0 || zoom <= 1.02) return;
    vp.setPointerCapture(e.pointerId);
    const isRight = !!vp.closest('.cs-r') && !locked;
    drag = { x: e.clientX, y: e.clientY, bx: isRight ? panR.x : panX, by: isRight ? panR.y : panY, isRight };
  });
  d.addEventListener('pointermove', e => {
    if (!drag) return;
    const nx = drag.bx + (e.clientX - drag.x), ny = drag.by + (e.clientY - drag.y);
    if (drag.isRight) { panR.x = nx; panR.y = ny; } else { panX = nx; panY = ny; }
    applyTransform();
  });
  d.addEventListener('pointerup', () => { drag = null; });
  d.addEventListener('pointercancel', () => { drag = null; });
  d.addEventListener('click', e => {
    const b = e.target.closest('[data-c]');
    if (!b) return;
    const actName = b.dataset.c;
    if (actName === 'close') { d.close(); d.remove(); return; }
    if (actName === 'lock') { locked = !locked; if (locked) { panR.x = panX; panR.y = panY; } return render(); }
    if (actName === 'swap') { [left, right] = [right, left]; [leftStack, rightStack] = [rightStack, leftStack]; return render(); }
    if (actName === 'prev-r') return stepCandidate(-1);
    if (actName === 'next-r') return stepCandidate(1);
    if (actName === 'pick-l') return commitPick('l');
    if (actName === 'pick-r') return commitPick('r');
    if (actName === 'rej-l') return commitReject('l');
    if (actName === 'rej-r') return commitReject('r');
  });
  d.addEventListener('keydown', e => {
    const k = e.key.toLowerCase();
    if (k === 's') { e.preventDefault(); [left, right] = [right, left]; [leftStack, rightStack] = [rightStack, leftStack]; render(); }
    else if (k === '1') { e.preventDefault(); commitPick('l'); }
    else if (k === '2') { e.preventDefault(); commitPick('r'); }
    else if (k === 'x') { e.preventDefault(); commitReject('r'); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); stepCandidate(-1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); stepCandidate(1); }
  });
  d.onclose = () => d.remove();
  render();
  document.body.append(d);
  d.showModal();
}

function openSurvey() {
  const s = S.stacks[S.cursor];
  if (!s) return;
  let items, burstMode = false;
  if (s.frames.length > 1 && !s.merged) {
    burstMode = true;
    items = s.frames.slice(0, 6).map(f => ({ id: f.id, frame: f, stack: s }));
  } else {
    const sameScene = S.stacks.filter(x => x.scene != null && x.scene === s.scene);
    const group = sameScene.length >= 2 ? sameScene.slice(0, 6) : S.stacks.slice(S.cursor, S.cursor + 4);
    if (group.length < 2) return toast('Need at least 2 frames for Survey');
    items = group.map(st => ({ id: shown(st).id, frame: shown(st), stack: st }));
  }
  const d = document.createElement('dialog');
  d.className = 'cs-modal cs-survey pc-dialog';
  d.setAttribute('aria-label', 'Survey culling');
  let alive = items.map(x => x.id), selIdx = 0;
  const maxSharp = Math.max(0, ...items.map(x => x.frame.sharpness || 0));
  const render = () => {
    const shownItems = items.filter(x => alive.includes(x.id));
    selIdx = Math.max(0, Math.min(shownItems.length - 1, selIdx));
    const dropped = items.length - shownItems.length;
    d.innerHTML =
      '<header class="cs-head"><strong>Survey (N) · ' + shownItems.length + ' of ' + items.length + '</strong>' +
      '<div class="cs-ctrl"><span class="cs-hint">Click × or press X to dismiss losers · Enter to save</span>' +
      '<button type="button" class="pc-btn" data-sv="reset"' + (dropped ? '' : ' disabled') + '>Reset</button>' +
      '<button type="button" class="pc-btn pri" data-sv="commit">' + (dropped ? 'Keep ' + shownItems.length + ' · Reject ' + dropped : 'Keep all ' + shownItems.length) + '</button>' +
      '<button type="button" class="pc-btn" data-sv="close">Cancel</button></div></header>' +
      '<div class="sv-grid count-' + Math.min(4, shownItems.length) + '">' +
      shownItems.map((it, idx) =>
        '<div class="sv-card' + (idx === selIdx ? ' sel' : '') + (shownItems.length === 1 ? ' winner' : '') + '" data-sv-idx="' + idx + '">' +
        '<img src="' + viewImage(it.frame) + '" alt="' + esc(it.frame.file) + '">' +
        (shownItems.length > 1 ? '<button type="button" class="sv-x" data-sv="drop" data-id="' + it.id + '" aria-label="Dismiss ' + esc(it.frame.file) + '">×</button>' : '') +
        '<span class="sv-cap">' + esc(stem(it.frame.file)) +
        (it.frame.sharpness != null ? ' · Sharp ' + Math.round(it.frame.sharpness) + (it.frame.sharpness === maxSharp ? ' (Best)' : '') : '') +
        (shownItems.length === 1 ? ' · WINNER' : '') + '</span></div>'
      ).join('') + '</div>';
  };
  const dropId = id => {
    if (alive.length <= 1) return;
    alive = alive.filter(x => x !== id);
    render();
  };
  const commit = () => {
    const keepSet = new Set(alive);
    d.close();
    if (burstMode) {
      const keepers = s.frames.filter(f => keepSet.has(f.id));
      keepFrames(s, keepers, {}, 'survey');
    } else {
      const changes = [];
      for (const it of items) {
        const keep = keepSet.has(it.id);
        for (const f of it.stack.frames) {
          changes.push({ id: f.id, flag: keep && f.id === it.id ? 'pick' : 'reject', note: '', via: 'survey' });
        }
      }
      const k = keepSet.size, r = items.length - k;
      act('Survey: kept ' + k + (r ? ', rejected ' + r : ''), changes);
      toast('Kept ' + k + (r ? ' · rejected ' + r : ''), true);
      draw();
    }
  };
  d.addEventListener('click', e => {
    const b = e.target.closest('[data-sv]');
    if (b) {
      if (b.dataset.sv === 'close') { d.close(); d.remove(); return; }
      if (b.dataset.sv === 'reset') { alive = items.map(x => x.id); return render(); }
      if (b.dataset.sv === 'drop') return dropId(+b.dataset.id);
      if (b.dataset.sv === 'commit') return commit();
    }
    const card = e.target.closest('[data-sv-idx]');
    if (card) { selIdx = +card.dataset.svIdx; render(); }
  });
  d.addEventListener('keydown', e => {
    const shownItems = items.filter(x => alive.includes(x.id));
    if (e.key === 'ArrowRight') { e.preventDefault(); selIdx = (selIdx + 1) % shownItems.length; render(); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); selIdx = (selIdx + shownItems.length - 1) % shownItems.length; render(); }
    else if (e.key.toLowerCase() === 'x') { e.preventDefault(); if (shownItems[selIdx]) dropId(shownItems[selIdx].id); }
    else if (e.key === 'Enter') { e.preventDefault(); commit(); }
  });
  d.onclose = () => d.remove();
  render();
  document.body.append(d);
  d.showModal();
}

function vCull() {
  const s = S.stacks[S.cursor], f = shown(s), st = status(s), n = S.stacks.length;
  const burst = isBurst(), sugg = s.kind === 'pano' || s.kind === 'bracket';
  const lrHere = st.src !== 'lr' && lrMark(f) ? '<span class="bd bd-lr">' + esc(lrWord(f)) + '</span>' : '';
  const hv = s.merged && s.merged.hdr_value;
  const compareId = s.merged && s.merged.kind === 'hdr' ? ((hv && hv.base_id) || (s.frames[1] && s.frames[1].id)) : null;
  const badges = (s.merged?.pano ? '' : s.merged ? '<button class="merge-pill" data-act="picker">' + mergeTag(s) + ' RAWs ▸</button>' +
      (hv ? hdrDetails(hv) : '') +
      (compareId ? '<button class="merge-pill compare-0ev" data-base-id="' + compareId + '">Hold 0 EV</button>' +
        '<button class="merge-pill hdr-map-btn" data-act="toggle-hdr-map" data-hdr-id="' + s.merged.id + '" aria-pressed="false">Map</button>' +
        (hv?.inspection ? '<button class="merge-pill hdr-map-btn" data-act="toggle-hdr-map" data-mode="clipped" data-hdr-id="' + s.merged.id + '" aria-pressed="false">Clipped</button>' : '') : '')
    : s.kind === 'pano' ? '<span class="bd bd-dot">Looks like a panorama</span>'
    : s.kind === 'bracket' ? '<span class="bd bd-dot">Looks like a bracket</span>'
    : burst && f.id === s.lead ? '<span class="bd bd-dot">Sharpest</span>' : '') +
    f.badges.map(b => '<span class="bd">' + esc(b) + '</span>').join('') + lrHere;
  // The button that made the decision shows pressed when you come back to the stack.
  const kept = s.frames.filter(x => isPick(S.dec[x.id])).length;
  const pressed = a => !st.done ? false : a === 'reject' ? st.v === 'reject' : st.v === 'reject' ? false
    : s.merged ? a === 'keep' && (isPick(S.dec[f.id]) || st.frame === f)
    : a === 'hero' ? st.v === 'hero'
    : a === 'keep-all' ? st.src !== 'lr' && kept === s.frames.length
    : st.v !== 'hero' && (st.src === 'lr' || !burst || kept < s.frames.length);
  const on = a => (pressed(a) ? ' on' : '');
  const cls = 'card' + (burst ? ' is-stack' : '') + (st.done ? ' st-' + st.v : '');
  const left = n - doneCount(), togo = left + (left === 1 ? ' stack' : ' stacks') + ' to go';
  // The RAW at 1:1 where the camera focused (or the centre); layoutWide() puts it in the rail and
  // loadBand() fills it in.
  const band = '<div class="band" id="band"><img alt="" draggable="false"><span class="bd">1:1 at ' +
    (f.af ? 'the AF point' : 'the centre') + '</span><span class="band-load">Decoding the RAW…</span></div>';
  const hudSub = formatHudSub(f, EXIF_CACHE.get(f.id));
  const hudHtml = '<div class="loupe-hud" id="loupe-hud"' + (S.hudMode === 'off' ? ' hidden' : '') + '><strong>' + esc(f.file) + '</strong><small>' + esc(hudSub) + '</small></div>';
  const deskTools = document.documentElement.classList.contains('wide')
    ? (compareId ? '<button class="tchip" data-act="toggle-wipe" aria-pressed="' + S.wipeOn + '" title="Toggle HDR split-wipe (\\)">\\ Wipe</button>' : '') +
      '<button class="tchip' + (S.showBlinkies ? ' warn' : '') + '" data-act="toggle-blinkies" aria-pressed="' + S.showBlinkies + '" title="Toggle clipping blinkies (J)">J Clip</button>' +
      '<button class="tchip" data-act="cycle-hud" aria-pressed="' + (S.hudMode !== 'off') + '" title="Cycle Loupe Info HUD (Shift+I)">HUD</button>' +
      '<button class="tchip" data-act="open-compare" title="Compare side by side (C)">Compare</button>' +
      (burst || S.stacks.length > 1 ? '<button class="tchip" data-act="open-survey" title="Survey burst or scene (N)">Survey</button>' : '')
    : '';
  return top(S.returnToReview ? backBtn('back-review', 'Review') : backBtn('days', 'Days'), dayTitle(S.day), S.matches ? '' : togo,
      '<div class="tools">' + deskTools + '<button class="ico af-tgl" data-act="toggle-af" aria-pressed="' + S.showAF + '" aria-label="Show the camera’s AF point">AF</button><button class="ico" data-act="grid" aria-label="Show every photo in a grid">' + IC.grid + '</button></div>',
      S.matches ? '<button class="mchip" data-act="matches">' + S.matches.n + ' match' + (S.matches.n === 1 ? '' : 'es') + ' first</button> · ' + left + ' to go' : '') +
    preTools() + '<div class="prog"><i style="width:' + (doneCount() / n * 100).toFixed(1) + '%"></i></div>' + budgetBar() +
    '<div class="stage" id="stage"><div class="' + cls + '">' +
      photo(f, afBox(f) + hudHtml + stLine(s, st) + '<div class="badges">' + badges + '</div>') + '</div>' + band + '</div>' +
    (s.merged?.pano ? panoActions(s) : '') +
    '<div class="rcol">' + (s.merged?.kind==='pano' ? panoNote(s) : '') + (burst ? '' : starRow(st.done && st.v !== 'reject' ? (frameMark(f) || {}).stars || 0 : 0)) +
    '<div class="bar"><button class="pb pb-rej' + on('reject') + '" data-act="reject">' + IC.x + '<span>Reject</span></button>' +
      '<button class="pb pb-undo" data-act="undo"' + (S.hist.length ? '' : ' disabled') + '>' + IC.undo + '<span>Undo</span></button>' +
      (s.merged ? '<button class="pb pb-sources" data-act="picker">' + IC.stack + '<span>Sources (' + (s.frames.length - 1) + ')</span></button>'
        : burst ? '<button class="pb pb-all' + (sugg && !st.done ? ' sugg' : '') + on('keep-all') + '" data-act="keep-all">' + IC.stack + '<span>Keep all ' + s.frames.length + '</span></button>' : '') +
      (burst ? '<button class="pb pb-keep' + on('keep') + '" data-act="choose">' + IC.stack + '<span>Choose</span></button></div>'
        : '<button class="pb pb-keep' + on('keep') + on('hero') + '" data-act="keep">' + IC.check + '<span>'+(s.merged?.kind==='pano'?'Keep pano':'Keep')+'</span></button></div>') + '</div>' +
    '<div class="hint">' + (burst ? 'P choose · A keep all' : 'P keep · 1–5 stars') + (s.merged ? ' · B sources' : '') + ' · X reject · C compare · N survey · J clip · Z focus</div>';
}

function sourceFooter(fr, sel, baseId) {
  const merged = sel.has(fr[0].id), n = fr.length - 1, k = sel.size - Number(merged);
  const raws = k + (k === 1 ? ' RAW' : ' RAWs');
  const label = !sel.size ? 'Reject all ' + fr.length
    : !merged ? 'Keep ' + raws + ' · reject merged'
    : k ? 'Keep merged + ' + raws : 'Keep merged · save ' + n + ' sources';
  return '<div class="pk-presets">' +
    '<button class="pb2" data-act="merged-only" aria-pressed="' + (merged && !k) + '">Merged only (default)</button>' +
    (S.stacks[S.cursor].merged.kind==='pano' ? '<button class="pb2" data-act="both" aria-pressed="'+(sel.size===fr.length)+'">Keep both</button>' : '') +
    (baseId ? '<button class="pb2" data-act="base-only" aria-pressed="' + (sel.size === 1 && sel.has(baseId)) + '">Base only</button>' : '') +
    '<button class="pb2" data-act="raws-only" aria-pressed="' + (!merged && k === n) + '">Keep all ' + n + ' RAWs (manual LR)</button></div>' +
    '<div class="foot"><button class="pb2 pri' + (sel.size ? '' : ' danger') + '" data-act="pk-keep">' + label + '</button></div>';
}

// The burst picker, as the iPhone's (CullPickerModel): a filmstrip whatever the burst's size, a
// tick on each frame to keep, and stars. Saving keeps what is ticked and rejects the rest.
function vStrip() {
  const s = S.stacks[S.cursor], fr = s.frames, pk = S.picker, f = fr[pk.view], on = pk.sel.has(f.id);
  const n = pk.sel.size, m = frameMark(f);
  const lrBadge = lrMark(f) && !(m && m.text.endsWith('in Lightroom')) ? '<span class="bd bd-lr">' + esc(lrWord(f)) + '</span>' : '';
  // The rail's 1:1 shows every frame at the same spot, the lead frame's AF point (loadBand).
  const title = s.merged ? mergeTag(s) + ' RAWs' : 'Burst of ' + fr.length;
  const leadTag = s.merged ? mergeName(s) : 'Sharpest';
  const strip = fr.map((x, i) => {
    const dng = s.merged && i === 0;
    const tag = dng ? '<span class="pk-tag">' + mergeName(s) + '</span>'
      : x.ev_label ? '<span class="pk-tag pk-ev">' + esc(x.ev_label) + '</span>'
      : x.id === s.lead ? '<i class="dot"></i>' : '';
    return '<button class="pk-th' + (dng ? ' pk-merged' : '') + (i === pk.view ? ' cur' : '') + '" data-act="view" data-i="' + i + '" aria-label="Show ' + esc(x.file) + '">' +
      thumb(x) + tag + (pk.sel.has(x.id) ? '<b>' + IC.check + '</b>' : '') + '</button>' +
      (dng ? '<span class="pk-div" aria-hidden="true"></span>' : '');
  }).join('');
  return top('<button class="tbtn" data-act="close-picker">Cancel</button>', title, 'Tick the keepers') +
    '<div class="pk-main" id="pk-main"><div class="pk-box">' + photo(f, afBox(f)) + '</div>' +
      '<div class="pk-bd">' + (s.merged?.pano?.weak.includes(f.id) ? '<span class="bd bd-dot">Weak alignment</span>' : '') + (f.id === s.lead ? '<span class="bd bd-dot">' + leadTag + '</span>' : '') + f.badges.map(b => '<span class="bd">' + esc(b) + '</span>').join('') + lrBadge + '</div>' +
      (m ? '<span class="pk-flag ' + m.v + '">' + esc(m.text) + (m.stars ? ' ' + starText(m.stars) : '') + '</span>' : '') +
      '<button class="pk-tick' + (on ? ' on' : '') + '" data-act="tick" aria-pressed="' + on + '" aria-label="Keep ' + esc(f.file) + '">' + IC.check + '</button>' +
      '<span class="pk-id">' + esc(stem(f.file)) + (f.ev_label ? ' · ' + esc(f.ev_label) : '') + ' · ' +
        (s.merged ? (pk.view === 0 ? mergeName(s) + ' · ' + (fr.length - 1) + ' source RAW' + (fr.length === 2 ? '' : 's')
          : 'RAW ' + pk.view + ' of ' + (fr.length - 1)) : (pk.view + 1) + '/' + fr.length) + '</span></div>' +
    '<div class="pk-strip">' + strip + '</div>' +
    starRow(pk.rate[f.id] || 0, 'Rate this frame') +
    '<p class="pk-note">← → browse · 1–5 rate · ' + (s.merged ? 'Space toggle' : 'P keep · X leave out') + ' · Z focus · Enter save</p>' +
    (s.merged ? sourceFooter(fr, pk.sel, s.merged.hdr_value?.base_id) :
      '<div class="foot"><button class="pb2" data-act="pk-reject">Reject all ' + fr.length + '</button>' +
      '<button class="pb2 pri" data-act="pk-keep"' + (n ? '' : ' disabled') + '>' + (n ? 'Keep ' + n + ' · reject ' + (fr.length - n) : 'Tick a keeper') + '</button></div>');
}

const clamp01 = v => Math.min(1, Math.max(0, v));
// Where a screen point falls on the photo, as fractions of the frame (the image is letterboxed
// by object-fit: contain, so the element's box is not the photo's box).
function imagePoint(el, cx, cy) {
  const r = el.getBoundingClientRect(), nw = el.naturalWidth || 3, nh = el.naturalHeight || 2;
  const sc = Math.min(r.width / nw, r.height / nh), dw = nw * sc, dh = nh * sc;
  return { u: clamp01((cx - r.left - (r.width - dw) / 2) / dw), v: clamp01((cy - r.top - (r.height - dh) / 2) / dh) };
}
function openFocus(id, u, v, ev = 0, scale = 1) {
  S.focus = { id, u, v, ev, scale, ret: S.screen };
  S.screen = 'focus';
  draw();
}
function focusStep(d) {
  if (!S.focus || S.screen !== 'focus') return;
  const s = S.stacks[S.cursor];
  if (!s || s.frames.length < 2) return;
  const i = s.frames.findIndex(x => x.id === S.focus.id);
  if (i < 0) return;
  const next = Math.max(0, Math.min(s.frames.length - 1, i + d));
  if (next === i) return;
  S.focus.id = s.frames[next].id;
  if (S.focus.ret === 'picker' && S.picker) S.picker.view = next;
  draw();
}
// From a card: Reject rejects the stack (all of a burst's frames). On a burst, Keep opens the
// picker on this frame rather than keeping it and rejecting the rest unseen.
function vFocus() {
  const f = frameById(S.focus.id), fromCard = S.focus.ret === 'cull', m = frameMark(f);
  const s = S.stacks[S.cursor], p = s?.merged?.pano;
  if (p?.width && p.height && f.id===s.lead) return panoFocus(s,p);
  const atAF = f.af && Math.abs(f.af[0] - S.focus.u) < 1e-3 && Math.abs(f.af[1] - S.focus.v) < 1e-3;
  const idx = s && s.frames.length > 1 ? s.frames.findIndex(x => x.id === f.id) : -1;
  const stepCtrl = idx >= 0 ? '<div class="tools"><button class="ico" data-act="focus-step" data-d="-1"' + (idx === 0 ? ' disabled' : '') + ' aria-label="Previous frame">‹</button>' +
    '<button class="ico" data-act="focus-step" data-d="1"' + (idx === s.frames.length - 1 ? ' disabled' : '') + ' aria-label="Next frame">›</button></div>' : '';
  const frameTag = idx >= 0 ? (s.merged ? (idx === 0 ? mergeName(s) : 'RAW ' + idx + ' of ' + (s.frames.length - 1)) : 'Frame ' + (idx + 1) + ' of ' + s.frames.length) + ' · ' : '';
  return top(backBtn('close-focus', 'Back'), 'Focus · ' + stem(f.file), frameTag + (f.hdr_key ? 'Matched HDR and base · 1:1' : atAF ? 'At the camera’s AF point' : '1:1 from the RAW') + ' · drag to look around', stepCtrl) +
    (m ? '<div class="fz-st ' + m.v + '">' + (m.v === 'reject' ? '✕ ' : '✓ ') + esc(m.text) + (m.stars ? ' ' + starText(m.stars) : '') + '</div>' : '') +
    '<div class="fz" id="fz"><img alt="" draggable="false"><div class="fz-load">Loading detail…</div></div>' +
    (f.hdr_key ? '<div class="hdr-tools">' + [-2, 0, 2.5].map(ev =>
      '<button class="merge-pill" data-act="hdr-shift" data-ev="' + ev + '" aria-pressed="' + (S.focus.ev === ev) + '">' +
      (ev > 0 ? '+' : '') + ev + ' EV</button>').join('') +
      '<button class="merge-pill compare-crop" disabled>Hold for base</button></div>' : '') +
    '<div class="fz-cap">' + (document.documentElement.classList.contains('wide') ? (idx >= 0 ? '← → step frames · ' : '') + 'Wheel to zoom · drag to pan · Esc to go back' : 'Drag to pan') + '</div>' +
    (fromCard ? '<div class="foot"><button class="pb2' + (m && m.v === 'reject' ? ' on-rej' : '') + '" data-act="reject">' +
      (S.stacks[S.cursor].frames.length > 1 ? 'Reject all ' + S.stacks[S.cursor].frames.length : 'Reject') + '</button>' +
      '<button class="pb2 pri' + (m && m.v !== 'reject' ? ' on-keep' : '') + '" data-act="keep">Keep</button></div>' : '');
}
function loadFocus() {
  const box = $('#fz', view);
  if (!box) return;
  if (box.classList.contains('pano-focus')) {
    const s = S.stacks[S.cursor];
    stopPano = window.panoViewer(box,s.merged.pano,S.focus,viewImage(s.frames[0]),getCrop,keepCrops);
    return;
  }
  const im = $('img', box), load = $('.fz-load', box), r = box.getBoundingClientRect();
  const dpr = Math.min(3, window.devicePixelRatio || 1);
  const w = Math.min(2400, Math.round(r.width * dpr * 1.6)), h = Math.min(2400, Math.round(r.height * dpr * 1.6));
  const { id, u, v } = S.focus;
  let preview = false;
  let pos = { x: 0, y: 0 }, cw = 0, scale = S.focus.scale || 1;
  const place = () => { im.style.transform = 'translate(' + pos.x + 'px,' + pos.y + 'px) scale(' + scale + ')'; };
  im.onload = () => {
    cw = im.naturalWidth / dpr; const ch = im.naturalHeight / dpr;      // one image pixel per device pixel
    im.style.width = cw + 'px'; im.style.height = ch + 'px';
    pos = { x: (r.width - cw * scale) / 2, y: (r.height - ch * scale) / 2 };
    if (preview) pos = { x: r.width / 2 - u * cw * scale, y: r.height / 2 - v * ch * scale };
    place();
    load.hidden = true;
  };
  im.onerror = () => { load.textContent = 'Could not decode this frame.'; };
  const url = '/m/api/crop/' + id + '?x=' + u.toFixed(4) + '&y=' + v.toFixed(4) + '&w=' + w + '&h=' + h;
  const key = frameById(id)?.hdr_key;
  const main = key ? url + hdrRevision(key) + '&ev=' + S.focus.ev : url;
  const compare = $('.compare-crop', view);
  const base = key && main.replace('/crop/' + id + '?', '/crop/' + S.stacks[S.cursor].merged.hdr_value.base_id + '?');
  const s = S.stacks[S.cursor];
  const neighborUrls = [];
  if (s && s.frames.length > 1) {
    const fi = s.frames.findIndex(x => x.id === id);
    for (const d of [1, -1]) {
      const nf = s.frames[fi + d];
      if (nf && !nf.is_merged) neighborUrls.push('/m/api/crop/' + nf.id + '?x=' + u.toFixed(4) + '&y=' + v.toFixed(4) + '&w=' + w + '&h=' + h);
    }
  }
  keepCrops((base ? [main, base] : [main]).concat(neighborUrls));
  getCrop(main, true).then(src => {
    if (!box.isConnected) return;
    im.src = src;
    for (const nu of neighborUrls) getCrop(nu).catch(() => {});
    if (!base) return;
    getCrop(base).then(async other => {
      const preload = new Image();
      preload.src = other;
      await preload.decode();
      if (!box.isConnected) return;
      compare.disabled = false;
      const swap = held => {
        if (!im.complete) return;
        im.onload = null;
        im.src = held ? other : src;
        compare.textContent = held ? 'Base' : 'Hold for base';
      };
      compare.onpointerdown = e => { compare.setPointerCapture(e.pointerId); swap(true); };
      compare.onlostpointercapture = () => { im.src = src; compare.textContent = 'Hold for base'; };
      compare.onkeydown = e => { if (e.key === ' ' && !e.repeat) swap(true); };
      compare.onkeyup = compare.onblur = () => swap(false);
    }).catch(() => { compare.textContent = 'Base unavailable'; });
  }).catch(e => {
    if (!box.isConnected || e.message === 'cancelled' || e.name === 'AbortError') return;
    const f = frameById(id);
    if (!f?.is_merged) return im.onerror();
    preview = true;
    $('.top small', view).textContent = 'Merged preview · full resolution unavailable';
    im.src = viewImage(f);
  });
  box.addEventListener('wheel', e => {
    if (!cw) return;
    e.preventDefault();
    const bounds = box.getBoundingClientRect(), x = e.clientX - bounds.left, y = e.clientY - bounds.top;
    const next = Math.max(.25, Math.min(8, scale * Math.exp(-e.deltaY * (e.deltaMode === 1 ? .03 : .002))));
    pos.x = x - (x - pos.x) * next / scale; pos.y = y - (y - pos.y) * next / scale;
    scale = next;
    if (S.focus) S.focus.scale = scale;
    place();
  }, { passive: false });
  let drag = null;
  box.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    drag = { x: e.clientX, y: e.clientY, px: pos.x, py: pos.y };
    try { box.setPointerCapture(e.pointerId); } catch (_) {}
  });
  box.addEventListener('pointermove', e => {
    if (!drag || !cw) return;
    pos.x = drag.px + e.clientX - drag.x;
    pos.y = drag.py + e.clientY - drag.y;
    place();
  });
  box.addEventListener('pointerup', () => { drag = null; });
  box.addEventListener('pointercancel', () => { drag = null; });
}
function closeFocus() {
  const ret = S.focus ? S.focus.ret : 'cull';
  S.focus = null;
  S.screen = ret;
  draw();
}

// The day grid: every photo, with what it ends up as -- the phone's decision, or your
// Lightroom flag where there is none or where yours won. Picks outlined, rejects greyed.
function finalMark(f) {
  const d = S.dec[f.id];
  if (d && d.state !== 'conflict' && d.flag !== 'none') return d.flag === 'reject' ? 'reject' : d.stars === 5 ? 'hero' : 'pick';
  if (isSource(d)) return 'source';
  if (f.lr && f.lr.pick) return f.lr.pick === 1 ? 'pick' : 'reject';
  return 'none';
}
const GRID_FILTERS = { all: 'All', picks: 'Picks', rejects: 'Rejects', none: 'Unflagged' };
function vGrid() {
  const all = S.stacks.flatMap((s, si) => s.frames.map((f, fi) => ({ f, s, si, fi, m: finalMark(f) })));
  const n = { pick: 0, reject: 0, none: 0, source: 0 };
  for (const x of all) n[x.m === 'hero' ? 'pick' : x.m]++;
  const keep = x => S.gridFilter === 'all' || (S.gridFilter === 'picks' ? (x.m === 'pick' || x.m === 'hero') : S.gridFilter === 'rejects' ? x.m === 'reject' : x.m === 'none');
  const tile = x => {
    const stars = (x.f.lr && x.f.lr.rating) || (S.dec[x.f.id] && S.dec[x.f.id].stars) || 0;
    return '<button class="gv-t m-' + x.m + '" data-act="grid-open" data-stack="' + x.si + '" aria-label="' + esc(x.f.file + ', ' + ({ pick: 'picked', hero: 'hero', reject: 'rejected', none: 'unflagged', source: 'merge source' })[x.m]) + '">' +
      thumb(x.f) +
      (x.s.frames.length > 1 ? '<span class="gv-n">' + (x.fi + 1) + '/' + x.s.frames.length + '</span>' : '') +
      (stars ? '<span class="gv-s">' + '★'.repeat(stars) + '</span>' : '') +
      (x.m === 'pick' || x.m === 'hero' ? '<b>' + (x.m === 'hero' ? IC.star : IC.check) + '</b>' : '') + '</button>';
  };
  const shown = all.filter(keep);
  return top(backBtn('grid', S.gridFrom === 'summary' ? 'Review' : 'Cards'), dayTitle(S.day),
      n.pick + ' picked · ' + n.reject + ' rejected · ' + n.none + ' unflagged' + (n.source ? ' · ' + n.source + ' merge source' + (n.source === 1 ? '' : 's') : ''),
      '<div class="tools"><button class="ico on" data-act="grid" aria-label="Back to the cards">' + IC.grid + '</button></div>') +
    preTools() + '<div class="dtools gv-tools"><div class="seg" role="tablist">' + Object.entries(GRID_FILTERS).map(([k, label]) =>
      '<button data-act="grid-filter" data-f="' + k + '" aria-selected="' + (S.gridFilter === k) + '">' + label + '</button>').join('') + '</div></div>' +
    '<div class="scroll"><div class="gv-grid">' + shown.map(tile).join('') + '</div>' +
    (shown.length ? '' : '<p class="note">Nothing here.</p>') +
    '<p class="note">Your decisions here, or your Lightroom flags from the last sync where you made none. Click a photo to open its card.</p>' +
    '<p class="note"><button class="link" data-act="reset-ask">Start this day over</button></p></div>';
}

const overdueReceipt = d => d.state === 'queued' && d.resendable === true;
const canSendDecision = d => d.state === 'draft' || d.state === 'missing' || overdueReceipt(d);

function vSummary() {
  let keep = 0, hero = 0, rej = 0, none = 0;
  const all = S.stacks.flatMap(s => s.frames);
  const inLr = new Set(S.stacks.filter(s => status(s).src === 'lr').flatMap(s => s.frames.map(f => f.id)));
  for (const f of all) {
    const d = S.dec[f.id];
    if (isSource(d)) continue;
    if (!d || d.flag === 'none') { if (!inLr.has(f.id)) none++; }
    else if (d.flag === 'reject') rej++;
    else if (d.stars === 5) hero++;
    else keep++;
  }
  const sources = all.filter(f => isSource(S.dec[f.id]));
  const unflagged = all.filter(f => {
    const d = S.dec[f.id];
    return !isSource(d) && (!d || d.flag === 'none') && !inLr.has(f.id);
  });
  const unflaggedGrid = '<div class="sm-grid">' + unflagged.map(f => '<button class="sm-th unflagged" data-act="review-open" data-id="' + f.id +
    '" aria-label="Review unflagged ' + esc(f.file) + '">' + thumb(f) +
    '<span class="sm-lab">' + esc(stem(f.file)) + '</span></button>').join('') + '</div>';
  const rejects = all.filter(f => S.dec[f.id] && S.dec[f.id].flag === 'reject' && S.dec[f.id].state !== 'conflict');
  const won = all.filter(f => S.dec[f.id] && S.dec[f.id].state === 'conflict');
  const wonGrid = '<div class="sm-grid">' + won.map(f => '<div class="sm-th won" title="' + esc(f.file) + '"><img src="' + img(f.id, 'thumb') + '" alt="" loading="lazy">' +
    '<span class="sm-lab">' + esc(lrShort(f)) + '</span></div>').join('') + '</div>';
  const skipped = lrDone();
  // Merge notes are distinct from the burst picker's "similar frame kept" note.
  const mergeIds = new Set(S.stacks.filter(s => s.merged).flatMap(s => s.frames.map(f => f.id)));
  const fromMerge = rejects.filter(f => mergeIds.has(f.id) && S.dec[f.id].note);
  const fromBurst = rejects.filter(f => !mergeIds.has(f.id) && S.dec[f.id].note);
  const outright = rejects.filter(f => !S.dec[f.id].note);
  // The large view steps through the rejects in this order. It is kept once here, not on each
  // thumbnail (that made the markup grow with the square of the rejects: 6.5 MB for 939).
  S.rejectOrder = fromMerge.concat(fromBurst, outright).map(f => f.id);
  const grid = list => '<div class="sm-grid">' + list.map(f => '<button class="sm-th" data-act="look" data-id="' + f.id +
    '" aria-label="Look at ' + esc(f.file) + '">' + thumb(f) + '</button>').join('') + '</div>';
  const open = firstOpen(0);
  const decided = all.map(f => S.dec[f.id]).filter(Boolean);
  const by = st => decided.filter(d => d.state === st).length;
  const unsent = decided.filter(canSendDecision).length, overdue = decided.filter(overdueReceipt).length;
  const queued = by('queued') - overdue, landed = by('landed');
  const lr = [];
  if (landed) lr.push(landed + ' in Lightroom');
  if (queued) lr.push(queued + ' waiting for the next Sync AI Cull Data');
  if (overdue) lr.push(overdue + (overdue === 1 ? ' Lightroom receipt overdue. Send this decision again.' : ' Lightroom receipts overdue. Send these decisions again.'));
  if (by('missing')) lr.push(by('missing') + ' not found in the last sync, will go again');
  if (skipped) lr.push(skipped + ' stack' + (skipped > 1 ? 's were' : ' was') + ' already flagged or rated in Lightroom and skipped');
  const b = budgetOf(), keptN = keptCount(), over = b ? keptN - b : 0;
  const mine = [];
  S.stacks.forEach((s, i) => { const st = status(s); if (st.done && st.v !== 'reject' && st.src !== 'lr') mine.push([s, i]); });
  const trim = over > 0 ? '<p class="sec">Kept · ' + keptN + ' of ' + b + '</p><div class="sm-grid">' + mine.map(([s, i]) => '<button class="sm-th kept" data-act="drop" data-stack="' + i +
      '" aria-label="Drop ' + esc(stem(shown(s).file)) + '"><img src="' + img(shown(s).id, 'thumb') + '" alt="" loading="lazy">' +
      (s.frames.length > 1 ? '<span class="sm-lab">' + s.frames.filter(f => isPick(S.dec[f.id])).length + ' of ' + s.frames.length + '</span>' : '') + '</button>').join('') +
      '</div><p class="note">' + over + ' over this shoot’s goal. ' + esc(goalWhy()) + '. Click a stack to drop it.</p>'
    : b ? '<p class="note">Kept ' + keptN + ' of this shoot’s goal of ' + b + ' (' + esc(S.day.budget.basis || S.day.budget.per_hour + ' an hour of shooting') + ').</p>' : '';
  const sendLabel = unsent ? 'Send ' + unsent + ' to Lightroom' : queued ? 'Waiting for Lightroom' : landed ? 'In Lightroom' : 'Send to Lightroom';
  return top(backBtn('back-cull', 'Cards'), dayTitle(S.day), open < 0 ? 'Day finished' : 'Rejects so far',
      '<div class="tools"><button class="ico" data-act="grid" aria-label="Show every photo in a grid">' + IC.grid + '</button></div>') +
    '<div class="scroll">' + (S.day.summary ? '<p class="dsum-top">' + S.day.summary.split('\n').map(esc).join('<br>') + '</p>' : '') +
      '<div class="counts"><div><b>' + keep + '</b><span>Kept</span></div><div><b>' + hero + '</b><span>Hero</span></div>' +
      '<div><b>' + rej + '</b><span>Rejected</span></div><div><b>' + none + '</b><span>Unflagged</span></div></div>' + trim +
      (lr.length ? '<p class="sec">Lightroom</p>' + lr.map(t => '<p class="note">' + esc(t) + '</p>').join('') : '') +
      (won.length ? '<p class="sec">Your Lightroom flag won</p>' + wonGrid +
        '<p class="note">Culling Bay said otherwise, but you had flagged ' + (won.length > 1 ? 'these' : 'this') + ' in Lightroom yourself, so Lightroom kept your flag. Change it there if Culling Bay was right.</p>' : '') +
      (unflagged.length ? '<p class="sec">Unflagged · ' + unflagged.length + '</p>' + unflaggedGrid +
        '<p class="note">Click an unflagged frame to decide it and return here.</p>' : '') +
      (rejects.length ? (fromMerge.length ? '<p class="sec">From merged stacks</p>' + grid(fromMerge) : '') +
        (fromBurst.length ? '<p class="sec">From bursts · similar frame kept</p>' + grid(fromBurst) : '') +
        (outright.length ? '<p class="sec">Rejected outright</p>' + grid(outright) : '') + '<p class="note">Click a frame to look at it large and rescue it.</p>'
        : '<p class="note">No rejects today.</p>') +
      (sources.length ? '<p class="sec">Merge sources</p><div class="sm-grid">' + sources.map(f => '<div class="sm-th" title="' + esc(f.file) + '">' + thumb(f) + '</div>').join('') +
        '</div><p class="note">Saved with their merged photo. Not flagged, and tagged “Merged source” in Lightroom.</p>' : '') +
      '<p class="note"><button class="link" data-act="reset-ask">Start this day over</button></p></div>' +
    '<div class="foot"><button class="pb2" data-act="days">Back to days</button><button class="pb2 pri" data-act="send"' + (unsent ? '' : ' disabled') + '>' + sendLabel + '</button></div>';
}

// A reject, large, from the review: step through the day's rejects with the arrows, rescue the
// ones that deserve it, click to check focus. Rescued frames stay in the run with a ✓ until you go back.
function vLarge() {
  const L = S.large, f = frameById(L.ids[L.i]), d = S.dec[f.id], rejected = !!d && d.flag === 'reject';
  return top(backBtn('close-large', 'Review'), stem(f.file), (L.i + 1) + ' of ' + L.ids.length + ' · ← → browse') +
    '<div class="lg" id="lg"><div class="pk-box">' + photo(f, afBox(f)) + '</div>' +
      '<span class="pk-flag ' + (rejected ? 'reject">Rejected' : 'keep">Rescued ✓') + '</span>' +
      (rejected && d.note ? '<span class="lg-note">' + esc(d.note.replace(NOTE_PREFIX, 'Similar frame kept: ')) + '</span>' : '') + '</div>' +
    '<div class="foot"><button class="pb2" data-act="close-large">Back</button>' +
      '<button class="pb2 pri" data-act="rescue" data-id="' + f.id + '"' + (rejected ? '' : ' disabled') + '>' + (rejected ? 'Rescue' : 'Rescued ✓') + '</button></div>';
}
function largeStep(d) {
  const L = S.large;
  L.i = Math.max(0, Math.min(L.ids.length - 1, L.i + d));
  draw();
}
function bindLarge() {
  const m = $('#lg', view);
  if (m) bindPhotoClick(m, frameById(S.large.ids[S.large.i]));
}

function draw() {
  clearTimeout(pollTimer);
  if (stopPano) { stopPano(); stopPano = null; }
  setCompare0EV(false);
  const perfT = performance.now();
  rememberStrip();
  const list = view.dataset.screen === 'days' && $('#days-list', view);
  if (list) S.daysScroll = list.scrollTop;   // where you were in the days, for coming back
  if (view.dataset.screen === 'pre-grid' && S.pre) S.pre.scroll = $('.pc-grid', view).scrollTop;
  const was = view.dataset.screen, sc = $(':scope > .scroll', view), keepTop = sc && was === S.screen ? sc.scrollTop : 0;
  const active = lastInputKey && view.contains(document.activeElement) ? { ...document.activeElement.dataset } : null;
  if (S.screen === 'picker' && !S.picker) S.screen = 'cull';
  if ((S.screen === 'cull' || S.screen === 'picker') && !S.stacks[S.cursor]) S.screen = 'summary';
  const scr = S.screen;
  view.innerHTML = scr === 'days' ? vDays() : scr === 'loading' ? vLoading('Loading the day…')
    : scr === 'error' ? vLoading(S.error || 'Something went wrong')
    : scr === 'pre-grid' ? vPreGrid() : scr === 'pre-card' ? vPreCard()
    : scr === 'picker' ? vStrip()
    : scr === 'summary' ? vSummary() : scr === 'focus' ? vFocus() : scr === 'grid' ? vGrid() : scr === 'large' ? vLarge() : vCull();
  view.dataset.screen = scr;
  if (scr === 'days') window.CB?.paintImport();
  if (scr === 'days' && S.daysScroll) { const l = $('#days-list', view); if (l) l.scrollTop = S.daysScroll; }
  if (keepTop) { const l = $(':scope > .scroll', view); if (l) l.scrollTop = keepTop; }   // a drop or rescue redraws the review
  if (scr === 'pre-grid') $('.pc-grid', view).scrollTop = S.pre.scroll;
  if (scr === 'summary' && ['cull', 'picker', 'focus', 'pre-grid', 'pre-card'].includes(was)) refreshDay();
  layoutWide();
  bindPhotos(view, perfT);
  restoreStrip();
  if (active && active.act) {
    const control = [...view.querySelectorAll('[data-act]')].find(b => Object.keys(active).every(k => b.dataset[k] === active[k]));
    if (control) control.focus({ preventScroll: true });
    else view.focus({ preventScroll: true });
  }
  if (scr === 'cull') {
    watchPano(S.stacks[S.cursor]);
    bindStage();
    loadBand();
    mountSplitWipeIfActive();
    loadCardExifAndFaces(shown(S.stacks[S.cursor]));
    schedulePrefetch(false);
    scheduleWarm();
  }
  if (scr === 'picker') { bindPickerSwipe(); loadBand(); loadCardExifAndFaces(S.stacks[S.cursor].frames[S.picker.view]); }
  else if (scr !== 'cull') keepCrops([]);
  if (scr === 'focus') requestAnimationFrame(loadFocus);
  if (scr === 'large') bindLarge();
}

/* The card and picker screens are drawn as one column of controls, then moved into the rail
   beside the photo, with the header above and the day's filmstrip below. */
function layoutWide() {
  if (!['cull', 'picker'].includes(S.screen)) return;
  const s = S.stacks[S.cursor], picking = S.screen === 'picker';
  if (picking) {
    const strip = $('.pk-strip', view);
    strip.dataset.stripKey = S.day.day + ':picker:' + s.id;
    strip.setAttribute('aria-label', s.merged ? 'Merged photo and source RAWs' : 'Burst frames');
    for (const b of strip.querySelectorAll('.pk-th')) b.setAttribute('aria-current', b.classList.contains('cur'));
  }
  if (!document.documentElement.classList.contains('wide')) return;
  const f = picking ? s.frames[S.picker.view] : shown(s), details = detailHTML(s, f);
  const header = document.createElement('header');
  header.className = 'wide-header';
  for (const el of view.querySelectorAll(':scope > .top, :scope > .net, :scope > .prog, :scope > .budget, :scope > .pc-tools')) header.append(el);
  view.prepend(header);
  const rail = document.createElement('aside');
  rail.className = 'detail-rail'; rail.setAttribute('aria-label', 'Photo details');
  const scroll = document.createElement('div');
  scroll.className = 'rail-scroll';
  scroll.innerHTML = '<div class="rail-head">' + details.head + '</div>' +
    '<section class="rail-sec rail-hist-sec"><div class="rail-sec-head"><span>Histogram</span><span class="rail-clip-stat" id="rail-clip-stat"></span></div>' +
    '<canvas class="rail-hist" id="rail-hist" width="256" height="54" aria-label="RGB luminance histogram"></canvas>' +
    '<div class="rail-exif" id="rail-exif">' + formatExifStrip(f, EXIF_CACHE.get(f.id)) + '</div></section>';
  const badges = $('.badges, .pk-bd', view);
  if (s.merged?.pano && !picking) scroll.append($('.pano-actions', view));
  if (badges) scroll.append(badges);
  if (!picking && scored()) {
    const other = closest(s);
    if (s.suggested && !status(s).done) scroll.insertAdjacentHTML('beforeend', '<span class="pc-suggest">★ Suggested</span>');
    if (other) scroll.insertAdjacentHTML('beforeend', '<button class="pc-link" data-act="compare-near">Compare side by side · ' +
      esc(stem(shown(other).file)) + '</button>');
  }
  let band = $('#band', view);
  if (!band) {
    band = document.createElement('div'); band.className = 'band'; band.id = 'band';
    band.innerHTML = '<img alt="" draggable="false"><span class="bd">1:1 · the same spot on every frame' +
      '</span><span class="band-load">Decoding the RAW…</span>';
  }
  const loupeSec = document.createElement('section');
  loupeSec.className = 'rail-sec rail-loupe-sec';
  loupeSec.innerHTML = '<div class="rail-sec-head"><span id="loupe-label">1:1 Loupe</span><div class="loupe-targets" id="loupe-targets">' +
    '<button type="button" class="tchip-sm" data-act="loupe-af" aria-pressed="' + (!S.loupeFace) + '">AF</button></div></div>';
  const crop = document.createElement('button');
  crop.className = 'rail-crop'; crop.dataset.act = 'rail-focus'; crop.dataset.id = f.id;
  crop.setAttribute('aria-label', 'Open focus at this spot');
  crop.append(band);
  loupeSec.append(crop);
  scroll.append(loupeSec);
  const body = document.createElement('div'); body.className = 'rail-facts'; body.innerHTML = details.body;
  scroll.append(body);
  const dock = document.createElement('div');
  dock.className = 'rail-dock';
  if (picking) {
    const tick = $('.pk-tick', view), flag = $('.pk-flag', view), id = $('.pk-id', view);
    if (flag) scroll.insertBefore(flag, body);
    if (id) scroll.insertBefore(id, body);
    tick.innerHTML = IC.check + '<span>Keep this frame</span>';
    dock.append(tick);
    for (const el of view.querySelectorAll(':scope > .stars, :scope > .pk-note, :scope > .pk-presets, :scope > .foot')) dock.append(el);
  } else {
    const line = $('.stline', view); if (line) scroll.insertBefore(line, body);
    const col = $('.rcol', view); dock.append(col);
    const hint = $('.hint', view); if (hint) dock.append(hint);
    view.insertAdjacentHTML('beforeend', dayFilmstrip());
  }
  dock.insertAdjacentHTML('beforeend', '<button class="link" data-act="keys">Keyboard shortcuts (?)</button>');
  rail.append(scroll, dock);
  view.append(rail);
}

/* ---------------------------------------------------------------- Darkroom inspection: Histogram, Blinkies, EXIF, Faces, Split-Wipe (DAN-519, DAN-522) */
function formatExifStrip(f, info) {
  const fmt = window.CB?.fmt;
  const bits = info && info.available !== false && fmt
    ? [fmt.shutter(info.shutter_s), fmt.aperture(info.aperture), info.iso ? 'ISO ' + fmt.iso(info.iso) : '', fmt.focal(info.focal_mm)].filter(Boolean)
    : [f.lens, f.ev_label, f.sharpness != null ? 'Sharp ' + Math.round(f.sharpness) : ''].filter(Boolean);
  return bits.length ? bits.map(x => '<span>' + esc(x) + '</span>').join('') : '<span class="rail-exif-dim">' + esc(f.lens || stem(f.file)) + '</span>';
}
function formatHudSub(f, info) {
  const fmt = window.CB?.fmt;
  const exp = info && info.available !== false && fmt
    ? [fmt.shutter(info.shutter_s), fmt.aperture(info.aperture), info.iso ? 'ISO ' + fmt.iso(info.iso) : '', fmt.focal(info.focal_mm)].filter(Boolean)
    : [];
  const full = S.hudMode === 'full' ? [info?.lens || f.lens, info?.camera, f.place].filter(Boolean) : [f.lens].filter(Boolean);
  return exp.concat(full).filter(Boolean).join(' · ') || f.file;
}
function paintDarkroomAnalysis(im, photoBox) {
  if (!document.documentElement.classList.contains('wide') || !im.naturalWidth) return;
  const histCanvas = $('#rail-hist', view), statEl = $('#rail-clip-stat', view);
  if (!histCanvas && !S.showBlinkies) return;
  const W = 160, H = Math.max(40, Math.round(160 * im.naturalHeight / im.naturalWidth));
  const off = document.createElement('canvas');
  off.width = W; off.height = H;
  const ctx = off.getContext('2d', { willReadFrequently: true });
  if (!ctx) return;
  try { ctx.drawImage(im, 0, 0, W, H); } catch (_) { return; }
  let data;
  try { data = ctx.getImageData(0, 0, W, H).data; } catch (_) { return; }
  const rBins = new Uint32Array(64), gBins = new Uint32Array(64), bBins = new Uint32Array(64);
  let hi = 0, sh = 0;
  const total = W * H;
  for (let i = 0; i < data.length; i += 4) {
    const r = data[i], g = data[i + 1], b = data[i + 2];
    rBins[r >> 2]++; gBins[g >> 2]++; bBins[b >> 2]++;
    if (r >= 252 || g >= 252 || b >= 252) hi++;
    if (r <= 3 && g <= 3 && b <= 3) sh++;
  }
  if (histCanvas) {
    const hc = histCanvas.getContext('2d');
    const cw = histCanvas.width, ch = histCanvas.height;
    hc.clearRect(0, 0, cw, ch);
    hc.strokeStyle = '#22262c'; hc.lineWidth = 1;
    for (const gx of [64, 128, 192]) { hc.beginPath(); hc.moveTo(gx, 0); hc.lineTo(gx, ch); hc.stroke(); }
    let peak = 1;
    for (let i = 1; i < 63; i++) peak = Math.max(peak, rBins[i], gBins[i], bBins[i]);
    const drawCh = (bins, fill, stroke) => {
      hc.beginPath(); hc.moveTo(0, ch);
      for (let i = 0; i < 64; i++) {
        const x = (i / 63) * cw, y = ch - Math.min(1, bins[i] / peak) * (ch - 4);
        hc.lineTo(x, y);
      }
      hc.lineTo(cw, ch); hc.closePath();
      hc.fillStyle = fill; hc.fill();
      hc.strokeStyle = stroke; hc.stroke();
    };
    drawCh(rBins, 'rgba(255,93,82,.26)', 'rgba(255,93,82,.78)');
    drawCh(gBins, 'rgba(65,209,138,.24)', 'rgba(65,209,138,.78)');
    drawCh(bBins, 'rgba(147,180,255,.26)', 'rgba(147,180,255,.82)');
    if (statEl) statEl.textContent = 'Hi ' + (hi * 100 / total).toFixed(1) + '% · Sh ' + (sh * 100 / total).toFixed(1) + '%';
  }
  if (photoBox) {
    photoBox.querySelectorAll('.blinkies-ov').forEach(el => el.remove());
    if (S.showBlinkies && S.screen === 'cull') {
      const ov = document.createElement('canvas');
      ov.className = 'blinkies-ov';
      ov.width = W; ov.height = H;
      const octx = ov.getContext('2d');
      const out = octx.createImageData(W, H);
      for (let i = 0; i < data.length; i += 4) {
        const r = data[i], g = data[i + 1], b = data[i + 2];
        if (r >= 252 || g >= 252 || b >= 252) { out.data[i] = 255; out.data[i + 1] = 68; out.data[i + 2] = 60; out.data[i + 3] = 185; }
        else if (r <= 3 && g <= 3 && b <= 3) { out.data[i] = 74; out.data[i + 1] = 148; out.data[i + 2] = 255; out.data[i + 3] = 175; }
      }
      octx.putImageData(out, 0, 0);
      photoBox.append(ov);
    }
  }
}

function loadCardExifAndFaces(f) {
  if (!f || !document.documentElement.classList.contains('wide')) return;
  clearTimeout(exifTimer);
  const fid = f.id;
  const paintInfo = info => {
    const ex = $('#rail-exif', view);
    if (ex) ex.innerHTML = formatExifStrip(f, info);
    const hud = $('#loupe-hud small', view);
    if (hud) hud.textContent = formatHudSub(f, info);
  };
  if (EXIF_CACHE.has(fid)) paintInfo(EXIF_CACHE.get(fid));
  else exifTimer = setTimeout(async () => {
    try {
      const r = await fetch('/m/api/info/' + fid + '?soft=1');
      if (!r.ok) return;
      const info = await r.json();
      EXIF_CACHE.set(fid, info);
      while (EXIF_CACHE.size > 120) EXIF_CACHE.delete(EXIF_CACHE.keys().next().value);
      const cur = S.screen === 'picker' ? S.stacks[S.cursor]?.frames[S.picker?.view] : shown(S.stacks[S.cursor] || { frames: [] });
      if (cur && cur.id === fid) paintInfo(info);
    } catch (_) {}
  }, 110);

  const paintFaces = faces => {
    const box = $('#loupe-targets', view);
    if (!box) return;
    if (S.loupeFace && !faces.some(x => x.id === S.loupeFace.id)) S.loupeFace = null;
    box.innerHTML = '<button type="button" class="tchip-sm" data-act="loupe-af" aria-pressed="' + (!S.loupeFace) + '">AF</button>' +
      faces.slice(0, 4).map((face, i) =>
        '<button type="button" class="tchip-sm" data-act="loupe-face" data-face="' + face.id + '" aria-pressed="' + (S.loupeFace?.id === face.id) + '">' +
        esc(face.person?.name || ('Face ' + (i + 1))) + '</button>').join('');
    const photoBox = $('#stage .photo', view);
    if (photoBox) {
      photoBox.querySelectorAll('.face-box').forEach(el => el.remove());
      if (S.loupeFace?.box) {
        const [x0, y0, x1, y1] = S.loupeFace.box;
        const el = document.createElement('span');
        el.className = 'face-box';
        Object.assign(el.style, { left: (x0 * 100) + '%', top: (y0 * 100) + '%', width: ((x1 - x0) * 100) + '%', height: ((y1 - y0) * 100) + '%' });
        photoBox.append(el);
      }
    }
  };
  if (FACES_CACHE.has(fid)) paintFaces(FACES_CACHE.get(fid));
  else if (location.hostname !== 'photos.dannywhite.co') {
    fetch('/m/api/photo/' + fid + '/faces').then(r => r.ok ? r.json() : null).then(res => {
      const faces = res?.faces || [];
      FACES_CACHE.set(fid, faces);
      while (FACES_CACHE.size > 120) FACES_CACHE.delete(FACES_CACHE.keys().next().value);
      const cur = S.screen === 'picker' ? S.stacks[S.cursor]?.frames[S.picker?.view] : shown(S.stacks[S.cursor] || { frames: [] });
      if (cur && cur.id === fid) paintFaces(faces);
    }).catch(() => {});
  }
}

function mountSplitWipeIfActive() {
  const s = S.stacks[S.cursor];
  if (!S.wipeOn || !document.documentElement.classList.contains('wide') || !s?.merged || s.merged.kind !== 'hdr') return;
  const baseId = s.merged.hdr_value?.base_id || s.frames[1]?.id;
  const photoBox = $('#stage .photo', view);
  if (!baseId || !photoBox) return;
  const baseUrl = img(baseId, 'view') + '&warm=0' + hdrRevision(s.merged.hdr_value?.inspection?.key);
  const wrap = document.createElement('div');
  wrap.className = 'wipe-layer';
  wrap.innerHTML =
    '<div class="wipe-base" style="clip-path:inset(0 ' + (100 - S.wipePct) + '% 0 0)"><img src="' + baseUrl + '" alt="0 EV base" draggable="false"></div>' +
    '<span class="wipe-tag left">0 EV BASE</span><span class="wipe-tag right">HDR MERGE</span>' +
    '<div class="wipe-line" style="left:' + S.wipePct + '%"><div class="wipe-knob">↔</div></div>' +
    '<div class="wipe-slider"><input type="range" min="0" max="100" value="' + Math.round(S.wipePct) + '" aria-label="HDR split-wipe position"></div>';
  photoBox.append(wrap);
  const setPct = pct => {
    S.wipePct = Math.max(0, Math.min(100, pct));
    $('.wipe-base', wrap).style.clipPath = 'inset(0 ' + (100 - S.wipePct) + '% 0 0)';
    $('.wipe-line', wrap).style.left = S.wipePct + '%';
    $('input', wrap).value = String(Math.round(S.wipePct));
  };
  const line = $('.wipe-line', wrap);
  let drag = false;
  line.addEventListener('pointerdown', e => { e.stopPropagation(); drag = true; line.setPointerCapture(e.pointerId); });
  line.addEventListener('pointermove', e => {
    if (!drag) return;
    const r = photoBox.getBoundingClientRect();
    setPct((e.clientX - r.left) / r.width * 100);
  });
  line.addEventListener('pointerup', () => { drag = false; });
  $('input', wrap).addEventListener('input', e => setPct(Number(e.target.value)));
  $('input', wrap).addEventListener('pointerdown', e => e.stopPropagation());
}
function dayFilmstrip() {
  return '<nav class="day-filmstrip" data-strip-key="' + esc(S.day.day + ':day') + '" aria-label="Day stacks">' +
    S.stacks.map((s, i) => {
      const f = shown(s), st = status(s), hint = scored() && s.suggested && !st.done;
      const tag = s.merged ? mergeTag(s) : s.frames.length;
      return '<button class="film-thumb' + (s.merged ? ' merged' : '') + (st.done ? ' st-' + st.v : '') + (i === S.cursor ? ' cur' : '') +
        '" data-act="film-jump" data-stack="' + i + '" aria-current="' + (i === S.cursor) + '" aria-label="' +
        esc(f.file + (hint ? ', suggested' : '') + (s.merged ? ', ' + tag + ' RAWs' : s.frames.length > 1 ? ', ' + tag + ' frames' : '') + (st.done ? ', ' + (st.v === 'reject' ? 'rejected' : 'kept') : '')) + '">' +
        thumb(f) + (hint ? '<b class="pc-star" title="Suggested">★</b>' : '') + (s.frames.length > 1 ? '<span>' + tag + '</span>' : '') + '</button>';
    }).join('') + '</nav>';
}
const stripPositions = new Map();
function rememberStrip() {
  const strip = $('[data-strip-key]', view);
  if (strip) stripPositions.set(strip.dataset.stripKey, [strip.scrollLeft, strip.scrollTop]);
}
function restoreStrip() {
  const strip = $('[data-strip-key]', view);
  if (!strip) return;
  const pos = stripPositions.get(strip.dataset.stripKey) || [0, 0];
  strip.scrollLeft = pos[0]; strip.scrollTop = pos[1];
  const cur = $('.cur', strip);
  if (!cur) return;
  // All adjustments happen before paint; never scroll the page or animate a new strip from zero.
  const r = strip.getBoundingClientRect(), c = cur.getBoundingClientRect();
  if (c.left < r.left + 8) strip.scrollLeft += c.left - r.left - 8;
  else if (c.right > r.right - 8) strip.scrollLeft += c.right - r.right + 8;
  if (c.top < r.top + 8) strip.scrollTop += c.top - r.top - 8;
  else if (c.bottom > r.bottom - 8) strip.scrollTop += c.bottom - r.bottom + 8;
}
function bindPhotoClick(stage, f) {
  let start = null;
  stage.addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target.closest('button, details') || !e.target.closest('.photo')) return;
    start = { x: e.clientX, y: e.clientY, moved: false, time: performance.now() };
    stage.setPointerCapture(e.pointerId);
  });
  stage.addEventListener('pointermove', e => {
    if (start && Math.hypot(e.clientX - start.x, e.clientY - start.y) > 6) start.moved = true;
  });
  stage.addEventListener('pointercancel', () => { start = null; });
  stage.addEventListener('pointerup', e => {
    const down = start; start = null;
    if (!down || down.moved || (f.hdr_key && performance.now() - down.time > 220) || Math.hypot(e.clientX - down.x, e.clientY - down.y) > 6) return;
    const p = imagePoint($('.photo img', stage), e.clientX, e.clientY);
    openFocus(f.id, p.u, p.v);
  });
}
view.addEventListener('wheel', e => {
  const strip = e.target.closest('[data-strip-key]');
  if (!strip || Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
  e.preventDefault();
  strip.scrollLeft += e.deltaY * (e.deltaMode === 1 ? 16 : 1);
}, { passive: false });
let prefetchTimer, prefetchGen = 0, warmTimer, lastWarmKey = '';
function schedulePrefetch(immediate) {
  clearTimeout(prefetchTimer);
  prefetchTimer = setTimeout(prefetch, immediate ? 0 : 80);
}
function scheduleWarm() {
  clearTimeout(warmTimer);
  warmTimer = setTimeout(warmUpcoming, 120);
}
function warmUpcoming() {
  if (S.screen !== 'cull') return;
  const ids = [];
  for (const offset of [0, 1, 2]) {
    const s = S.stacks[S.cursor + offset];
    if (!s || s.merged) continue;
    const v = shown(s);
    if (v && !ids.includes(v.id)) ids.push(v.id);
    if (ids.length >= 3) break;
  }
  if (!ids.length) return;
  const key = (S.day ? S.day.day : '') + ':' + ids.join(',');
  if (key === lastWarmKey) return;
  lastWarmKey = key;
  fetch('/m/api/warm?ids=' + ids.join(','), { priority: 'low' }).catch(() => {});
}
function prefetch() {
  if (S.screen !== 'cull') return;
  const gen = ++prefetchGen;
  const tasks = [];
  const seen = new Set();
  const add = (url, fid) => {
    if (!url || seen.has(url)) return;
    seen.add(url);
    if (isViewDecoded(url)) { rememberImage(url, IMG_CACHE.get(url)); return; }
    tasks.push({ url, fid });
  };
  // Priority-ordered bi-directional window: immediate next/prev cards first so rapid flips
  // and Undo never queue behind distant burst thumbnails.
  for (const offset of [1, 2, -1, 3, 4, -2, 5, 6, -3, 7, 8]) {
    const s = S.stacks[S.cursor + offset];
    if (!s) continue;
    const v = shown(s);
    add(viewImage(v), v.id);
  }
  for (const offset of [1, 2, 3]) {
    const s = S.stacks[S.cursor + offset];
    if (!s) continue;
    for (const f of s.frames.slice(0, 6)) add(thumbImage(f), f.id);
  }
  let idx = 0, active = 0;
  const pump = () => {
    while (active < 3 && idx < tasks.length && gen === prefetchGen) {
      const { url, fid } = tasks[idx++];
      active++;
      const im = new Image();
      im.decoding = 'async';
      const done = () => { active--; pump(); };
      im.onload = () => {
        if (fid) noteAR(fid, im);
        rememberImage(url, im);
        if (typeof im.decode === 'function') im.decode().catch(() => {}).finally(done);
        else done();
      };
      im.onerror = done;
      im.src = url;
    }
  };
  pump();
}
function bandUrls() {   // this card's 1:1 and the next two cards', for keepCrops
  const out = [];
  for (let k = 0; k <= 2 && S.bandSize; k++) {
    const s = S.stacks[S.cursor + k];
    if (!s) break;
    if (s.merged) continue;
    const v = shown(s);
    out.push(cropUrl(v, spotOf(v), S.bandSize));
  }
  return out;
}

/* ---------------------------------------------------------------- 1:1 crops */
// A crop is a full RAW decode on the PC, a second or more each. They go through one queue, one at
// a time, and the ones for cards you've moved past are cancelled: a browser opens only six
// connections to the PC, and saving a tap must never wait behind them.
const CROPS = { done: new Map(), queue: [], live: null };
function getCrop(url, urgent) {
  if (CROPS.done.has(url)) return Promise.resolve(CROPS.done.get(url));
  let job = (CROPS.live && CROPS.live.url === url && !CROPS.live.ctrl.signal.aborted ? CROPS.live : null) || CROPS.queue.find(j => j.url === url);
  if (!job) {
    job = { url, waiters: [] };
    if (urgent) CROPS.queue.unshift(job); else CROPS.queue.push(job);
  } else if (urgent && CROPS.queue.includes(job)) {
    CROPS.queue.splice(CROPS.queue.indexOf(job), 1); CROPS.queue.unshift(job);
  }
  const p = new Promise((res, rej) => job.waiters.push({ res, rej }));
  pumpCrops();
  return p;
}
function keepCrops(urls) {   // cancel every crop not in urls
  const keep = new Set(urls);
  for (const j of CROPS.queue.filter(j => !keep.has(j.url))) j.waiters.forEach(w => w.rej(new Error('cancelled')));
  CROPS.queue = CROPS.queue.filter(j => keep.has(j.url));
  if (CROPS.live && !keep.has(CROPS.live.url)) CROPS.live.ctrl.abort();
}
async function pumpCrops() {
  if (CROPS.live || !CROPS.queue.length) return;
  const job = CROPS.live = CROPS.queue.shift();
  job.ctrl = new AbortController();
  try {
    const r = await fetch(job.url, { signal: job.ctrl.signal });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const u = URL.createObjectURL(await r.blob());
    CROPS.done.set(job.url, u);
    while (CROPS.done.size > 24) { const [k, old] = CROPS.done.entries().next().value; URL.revokeObjectURL(old); CROPS.done.delete(k); }
    job.waiters.forEach(w => w.res(u));
  } catch (e) {
    job.waiters.forEach(w => w.rej(e));
  }
  CROPS.live = null;
  pumpCrops();
}
const faceEyeSpot = face => face?.box ? [(face.box[0] + face.box[2]) / 2, face.box[1] + (face.box[3] - face.box[1]) * 0.38] : null;
const spotOf = f => f.af || [0.5, 0.5];
const railSpot = f => (S.loupeFace && faceEyeSpot(S.loupeFace)) || (S.screen === 'picker' ? spotOf(leadOf(S.stacks[S.cursor])) : spotOf(f));
const cropUrl = (f, spot, sz) => '/m/api/crop/' + f.id + '?x=' + spot[0].toFixed(4) + '&y=' + spot[1].toFixed(4) + '&w=' + sz.w + '&h=' + sz.h;
const afBox = f => (f.af ? '<span class="af" style="left:' + (f.af[0] * 100).toFixed(2) + '%;top:' + (f.af[1] * 100).toFixed(2) + '%"></span>' : '');
function devSize(el) {   // an element's size in device pixels: one RAW pixel each is 1:1
  const r = el.getBoundingClientRect(), dpr = Math.min(3, window.devicePixelRatio || 1);
  return { w: Math.min(2400, Math.round(r.width * dpr)), h: Math.min(2400, Math.round(r.height * dpr)) };
}
function dropBand() {
  const band = $('#band', view);
  if (band) band.remove();
}
function showCrop(box, url, urgent) {
  const im = $('img', box), load = $('.band-load', box);
  getCrop(url, urgent).then(u => {
    if (!box.isConnected) return;
    im.onload = () => { load.hidden = true; };
    im.src = u;
  }).catch(e => { if (box.isConnected && e.message !== 'cancelled' && e.name !== 'AbortError') load.textContent = 'Could not decode this frame'; });
}
function loadBand() {
  const band = $('#band', view), s = S.stacks[S.cursor];
  if (!band || !s) { keepCrops([]); return; }
  if (band.getBoundingClientRect().height < BAND_MIN) { keepCrops([]); return dropBand(); }
  const picking = S.screen === 'picker', f = picking ? s.frames[S.picker.view] : shown(s);
  // Some merged DNGs have readable previews but no LibRaw decode. Only request a
  // full crop on explicit focus, including when prefetching adjacent cards/frames.
  if (s.merged && f === s.frames[0]) {
    keepCrops([]);
    band.classList.add('merged-preview');
    $('.bd', band).textContent = 'Merged preview · click for 1:1 DNG';
    $('.band-load', band).hidden = true;
    $('img', band).src = viewImage(f);
    return;
  }
  S.bandSize = devSize(band);
  const lbl = $('#loupe-label', view);
  if (lbl) lbl.textContent = S.loupeFace ? '1:1 Loupe · ' + (S.loupeFace.person?.name || 'Eyes') : f.af ? '1:1 Loupe · AF' : '1:1 Loupe · Center';
  // In a burst: this frame, the next two and the one before, so flipping frames holds the crop still.
  const near = picking && linkedUrls(S.bandSize);
  const urls = picking ? near.slice(0, 3).concat(near.length > 3 ? near.slice(-1) : []) : bandUrls();
  keepCrops(urls);
  showCrop(band, cropUrl(f, railSpot(f), S.bandSize), true);
  for (const u of urls.slice(1)) getCrop(u).catch(() => {});   // so the next bands are there on arrival
}
function linkedUrls(size) {   // a burst's frames at the lead's spot, nearest the one shown first
  const s = S.stacks[S.cursor], pk = S.picker, spot = spotOf(leadOf(s));
  const order = s.frames.slice(pk.view).concat(s.frames.slice(0, pk.view));
  return order.filter(f => !s.merged || f !== s.frames[0]).map(f => cropUrl(f, spot, size));
}

/* ---------------------------------------------------------------- moving and clicking */
// A click on the photo opens the 1:1 focus check at that spot; a mouse drag never decides.
function go(d) {
  const n = S.stacks.length;
  if (d > 0 && S.cursor === n - 1) { S.screen = 'summary'; return draw(); }
  S.cursor = Math.max(0, Math.min(n - 1, S.cursor + d));
  saveProgress();
  draw();
}
function bindStage() {
  const stage = $('#stage', view);
  if (stage && $('.card', stage)) bindPhotoClick(stage, shown(S.stacks[S.cursor]));
}
function bindPickerSwipe() {
  const m = $('#pk-main', view);
  if (m) bindPhotoClick(m, S.stacks[S.cursor].frames[S.picker.view]);
}
function stripView(i) { const n = S.stacks[S.cursor].frames.length; S.picker.view = Math.max(0, Math.min(n - 1, i)); draw(); }
function selectFrame(id, on) { if (on) S.picker.sel.add(id); else S.picker.sel.delete(id); }
function toggleFrame(s) {
  const f = s.frames[S.picker.view];
  selectFrame(f.id, !S.picker.sel.has(f.id));
  draw();
}
function savePicker(s) {
  if (s.merged) return commitMerged(s, S.picker.sel, S.picker.rate, 'burst');
  const keeps = s.frames.filter(f => S.picker.sel.has(f.id));
  if (keeps.length) keepFrames(s, keeps, S.picker.rate, 'burst');
}
function rateFrame(n) {
  const f = S.stacks[S.cursor].frames[S.picker.view];
  S.picker.rate[f.id] = n; selectFrame(f.id, true); draw();
}

const showDetails = f => { if (f) window.CB?.details({ id: f.id, file: f.file }); };

function showKeys() {
  const merged = S.stacks[S.cursor]?.merged;
  const rows = [
    ['P / K / ↑', 'Keep · open a burst picker'], ['X / ↓', 'Reject'], ['1–5', 'Keep with stars · rate the frame in a burst'],
    ['← / →', 'Browse (and step frames in 1:1 Focus)'], ['Z / F', 'Focus at the AF point or face'],
    ['C / N', 'Synchronized Compare (C) · Survey elimination (N)'],
    ['J / \\', 'Clipping blinkies (J) · HDR Split-Wipe (\\)'],
    ['I / Shift+I', 'Details & Find in Lightroom (I) · Cycle Loupe HUD (Shift+I)'],
    ['Ctrl / Cmd + Z', 'Undo'], ['Backspace', 'Undo, on a card or in a burst'],
    ['G', 'Grid'], ...(merged ? [['B / Enter', 'Open sources'], ['Space', 'Toggle the current frame in Sources']]
      : [['A', 'Keep all frames in a burst'], ['B / Enter', 'Open burst picker']]),
    ['Esc', 'Back (not from a card: Days is the button)'], ['?', 'Keyboard shortcuts'],
  ];
  const el = $('#sheet');
  el.innerHTML = '<div class="sheet key-sheet" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">' +
    '<p class="sh-q">Keyboard shortcuts</p><dl>' + rows.map(([k, v]) => '<dt>' + k + '</dt><dd>' + v + '</dd>').join('') +
    '</dl><p class="sh-muted">' + (merged ? 'Keep picks the merged DNG and saves its source RAWs, unflagged and tagged as merge sources. In Sources, Enter keeps the checked frames; with the merged photo unchecked, the rest are rejected.'
      : 'In a burst: P ticks the frame, X unticks it, Enter keeps what is ticked and rejects the rest.') + '</p>' +
    '<button class="pb2" data-act="close-sheet">Close</button></div>';
  S.sheet = true; el.hidden = false;
  $('[data-act="close-sheet"]', el).focus();
}
function onKey(e) {
  if (document.querySelector('dialog[open]')) return;
  const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  if (e.target.closest('input, textarea, select, [contenteditable="true"]')) return;
  if (e.ctrlKey || e.metaKey || e.altKey) {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && k === 'z' && S.day && !S.sheet) {
      e.preventDefault(); if (!e.repeat) undo();
    }
    return;
  }
  // Native button activation gets the only Enter/Space action, including held keys.
  if ((k === 'Enter' || k === ' ') && e.target.closest('button, a, [role="button"]')) {
    if (e.repeat) e.preventDefault();
    return;
  }
  const decisions = ['p', 'k', 'x', 'ArrowUp', 'ArrowDown', '1', '2', '3', '4', '5', 'a', 'Backspace', 'Enter'];
  if (e.repeat && decisions.includes(k)) { e.preventDefault(); return; }
  if (k === 'Escape') {
    e.preventDefault();
    if (S.sheet) closeSheet();
    else if (S.screen === 'focus') closeFocus();
    else if (S.screen === 'picker') closePicker();
    else if (inPre()) preAction(S.screen === 'pre-card' ? 'pre-grid' : 'pre-exit');
    else if (S.screen === 'large') { S.large = null; S.screen = 'summary'; draw(); }
    else if (S.screen === 'grid') { S.screen = S.gridFrom || 'cull'; S.gridFrom = null; draw(); }
    else if (S.screen === 'summary') { S.screen = 'cull'; draw(); }
    return;   // on a card Esc does nothing: Days is the way out, and Undo is kept

  }
  if (S.sheet) {
    if (k === 'Tab') {
      const controls = [...$('#sheet').querySelectorAll('button:not(:disabled), a[href]')];
      if (controls.length && ((e.shiftKey && e.target === controls[0]) || (!e.shiftKey && e.target === controls[controls.length - 1]))) {
        e.preventDefault(); controls[e.shiftKey ? controls.length - 1 : 0].focus();
      }
    }
    return;
  }
  if (inPre()) {
    if (S.screen === 'pre-grid') {
      if (k === 'g') { e.preventDefault(); return preAction('pre-cards'); }
      if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', ' ', 'z', 'r'].includes(k)) {
        const pics = [...view.querySelectorAll('.pc-pic')];
        if (!pics.length) return;
        const cur = pics.indexOf(document.activeElement);
        if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(k)) {
          e.preventDefault();
          const cols = Math.max(1, Math.round(($('.pc-tiles', view)?.clientWidth || 800) / 220));
          const step = k === 'ArrowRight' ? 1 : k === 'ArrowLeft' ? -1 : k === 'ArrowDown' ? cols : -cols;
          const next = cur < 0 ? 0 : Math.max(0, Math.min(pics.length - 1, cur + step));
          pics[next].focus();
          return;
        }
        const activeBtn = cur >= 0 ? pics[cur] : pics[0];
        const sid = +activeBtn.dataset.id, st = S.day.stacks[sid];
        if (k === ' ' && e.shiftKey || k === 'z') {
          if (st) { e.preventDefault(); const f = shown(st), sp = spotOf(f); return openFocus(f.id, sp[0], sp[1]); }
        }
        if (k === ' ' && !e.shiftKey && activeBtn.dataset.act === 'pre-mark') {
          e.preventDefault(); return preAction('pre-mark', { id: sid });
        }
        if (k === 'r') {
          const rowEl = activeBtn.closest('.pc-row');
          if (rowEl) { e.preventDefault(); return preAction('pre-reject-row', { row: rowEl.dataset.row }); }
        }
      }
      return;
    }
    const curS = S.stacks[S.cursor];
    if (k === 'z' || k === 'f') { e.preventDefault(); const f = shown(curS), sp = spotOf(f); return openFocus(f.id, sp[0], sp[1]); }
    if (k === 'i') { e.preventDefault(); return showDetails(shown(curS)); }
    if (k === 'c') { e.preventDefault(); const near = closest(curS) || S.day.stacks[curS.id + 1]; if (near) return openCompare({ mode: 'stacks', leftStack: curS, rightStack: near }); return; }
    if (k === ' ') { e.preventDefault(); return preAction('pre-skip'); }
    if (/^[1-5]$/.test(k)) {
      e.preventDefault();
      if (status(curS).done) return;
      if (isBurst()) { openPicker(true); return rateFrame(+k); }
      return decide('keep', +k);
    }
    const action = {
      g: 'pre-grid', ArrowLeft: 'pre-prev', ArrowRight: 'pre-next', x: 'pre-reject', ArrowDown: 'pre-reject',
      p: 'pre-keep', k: 'pre-keep', ArrowUp: 'pre-keep', b: 'pre-picker', Backspace: 'undo',
    }[k];
    if (!action) return;
    e.preventDefault();
    if (action === 'undo') return undo();
    if (action === 'pre-picker' && curS.frames.length === 1) return;
    return preAction(action, { id: curS.id });
  }
  if (k === 'g' && S.picker?.from) return;
  if (k === '?') { e.preventDefault(); return showKeys(); }
  if (!S.day) return;
  if (k === 'Backspace') {   // undo, but only where a tap was just made: the card and the picker
    if (S.screen === 'cull' || S.screen === 'picker') { e.preventDefault(); undo(); }
    return;
  }
  if (k === 'g' && ['cull', 'picker', 'focus', 'large', 'summary', 'grid'].includes(S.screen)) {
    e.preventDefault();
    if (S.screen === 'grid') { S.screen = S.gridFrom || 'cull'; S.gridFrom = null; }
    else { S.gridFrom = S.screen; S.screen = 'grid'; }
    return draw();
  }
  if (k === 'ArrowLeft' || k === 'ArrowRight') {
    const d = k === 'ArrowRight' ? 1 : -1;
    e.preventDefault();
    if (S.screen === 'large') return largeStep(d);
    if (S.screen === 'focus') return focusStep(d);
    if (S.screen === 'picker') return stripView(S.picker.view + d);
    if (S.screen === 'cull') return go(d);
    return;
  }
  const s = S.stacks[S.cursor], picking = S.screen === 'picker';
  if (!s) return;
  if ((k === 'z' || k === 'f') && ['cull', 'picker', 'large'].includes(S.screen)) {
    e.preventDefault();
    const f = picking ? s.frames[S.picker.view] : S.screen === 'large' ? frameById(S.large.ids[S.large.i]) : shown(s), sp = spotOf(f);
    return openFocus(f.id, sp[0], sp[1]);
  }
  if (k === 'i' && e.shiftKey && S.screen === 'cull') {
    e.preventDefault();
    const order = ['off', 'compact', 'full'];
    S.hudMode = order[(order.indexOf(S.hudMode) + 1) % order.length];
    store('cbm-hud', S.hudMode);
    return draw();
  }
  if (k === 'j' && S.screen === 'cull') {
    e.preventDefault();
    S.showBlinkies = !S.showBlinkies;
    return draw();
  }
  if (k === '\\' && S.screen === 'cull' && s.merged?.kind === 'hdr') {
    e.preventDefault();
    S.wipeOn = !S.wipeOn;
    return draw();
  }
  if (k === 'c' && S.screen === 'cull') {
    e.preventDefault();
    return openCompare(defaultCompareConfig());
  }
  if (k === 'n' && S.screen === 'cull') {
    e.preventDefault();
    return openSurvey();
  }
  if (k === 'i' && !e.shiftKey && ['cull', 'picker', 'focus', 'large'].includes(S.screen)) {
    e.preventDefault();
    return showDetails(picking ? s.frames[S.picker.view] : S.screen === 'focus' ? frameById(S.focus.id)
      : S.screen === 'large' ? frameById(S.large.ids[S.large.i]) : shown(s));
  }
  if (picking) {
    if (s.merged && k === ' ') { e.preventDefault(); if (!e.repeat) toggleFrame(s); return; }
    if (/^[1-5]$/.test(k)) { e.preventDefault(); return rateFrame(+k); }
    if (['p', 'k', 'ArrowUp', 'x', 'ArrowDown'].includes(k)) {
      e.preventDefault(); selectFrame(s.frames[S.picker.view].id, !['x', 'ArrowDown'].includes(k)); return draw();
    }
    if (k === 'a') { e.preventDefault(); return decide('all'); }
    if (k === 'Enter') { e.preventDefault(); return savePicker(s); }
    return;
  }
  const focusCull = S.screen === 'focus' && S.focus.ret === 'cull';
  if (S.screen !== 'cull' && !focusCull) return;
  if (['p', 'k', 'ArrowUp', 'x', 'ArrowDown', 'a', 'b', 'Enter'].includes(k) || /^[1-5]$/.test(k)) {
    e.preventDefault();
    if (e.repeat) return;   // a held key must not flip a photo between kept and untagged
    if (k === 'a' && !isBurst()) return;
    if ((k === 'b' || k === 'Enter') && s.frames.length < 2) return;
    const at = focusCull ? S.focus.id : null;   // a burst's picker opens on the frame in focus
    if (focusCull) { S.focus = null; S.screen = 'cull'; }
    if (['p', 'k', 'ArrowUp'].includes(k)) return isBurst() ? openPicker(at === null, at) : decide('keep');
    if (['x', 'ArrowDown'].includes(k)) return decide('reject');
    if (/^[1-5]$/.test(k)) {   // on a burst this must not keep one frame and reject the rest unseen
      if (!isBurst()) return decide('keep', +k);
      openPicker(false, at);
      return rateFrame(+k);
    }
    if (k === 'a' && isBurst()) return decide('all');
    if (k === 'b' || k === 'Enter') return openPicker(false, at);
    if (focusCull) draw();
  }
}

/* ---------------------------------------------------------------- navigation */
// Leaving a day: its Undo history is kept for when it opens again this session.
function leaveDay() {
  if (S.day) S.hists.set(S.day.day, S.hist.filter(h => !h.skip));
  S.pre = null; S.best = false; S.returnToReview = false;
  S.day = null; S.stacks = []; S.hist = []; S.picker = null; S.focus = null; S.large = null;
}
let openSeq = 0;   // the day being opened: a late answer for another one is dropped
async function showDays() {
  openSeq++;
  leaveDay();
  S.screen = 'days';
  if (location.hash !== '#/') history.replaceState(null, '', '#/');
  draw();
  await refreshDayList();
}
// Fetches the days (a 304 when nothing changed) and redraws the list only if it did, keeping the
// scroll position and the open years.
let daysSeq = 0;
async function refreshDayList() {
  const seq = ++daysSeq;
  let list;
  try { list = (await getJSON('/m/api/days')).days; }
  catch (e) {
    if (seq !== daysSeq || S.screen !== 'days') return;
    if (S.days) return toast('Could not refresh the days: ' + e.message);
    S.screen = 'error'; S.error = 'Could not load days: ' + e.message; return draw();
  }
  if (seq !== daysSeq) return;
  const sig = JSON.stringify(list);
  if (sig === S.daysSig) return;
  S.days = list; S.daysSig = sig;
  window.CB?.setSyncHooks({ unsentDays: unsentDays(), onSendAll: openSendAll });
  if (location.hash === '#send-all') { history.replaceState(null, '', '#/'); openSendAll(); return; }
  if (S.screen === 'days') draw();
}
// Taps for this day still in the queue (made offline, or not saved yet): the day as loaded doesn't
// have them, so they are laid over it in order, an undo taking back its decide (the iPhone's
// layQueued). Returns the newest position still queued for the day.
function layQueued(day) {
  const before = {};
  let at = null;
  for (const it of qRead()) {
    if (it.kind === 'decide' && it.body.day === day) {
      before[it.body.action_id] = it.body.changes.map(c => [c.id, copy(S.dec[c.id])]);
      for (const c of it.body.changes) S.dec[c.id] = decisionOf(c);
    } else if (it.kind === 'undo' && before[it.body.action_id]) {
      for (const [id, d] of before[it.body.action_id]) { if (d) S.dec[id] = d; else delete S.dec[id]; }
      delete before[it.body.action_id];
    } else if (it.kind === 'progress' && it.day === day) at = it.body;
  }
  return at;
}
// The day's stacks, a search's matches first, and its decisions with the queued taps laid over
// them. Returns the newest position still queued for the day.
function arrange(body) {
  S.stacks = body.stacks; S.dec = {}; S.matches = null;
  for (const s of S.stacks) for (const f of s.frames) if (f.decision) S.dec[f.id] = f.decision;
  const queuedAt = layQueued(body.day), match = S.match;
  if (match) {
    const ids = new Set(match.ids), first = S.stacks.filter(s => s.frames.some(f => ids.has(f.id)));
    if (first.length && first.length < S.stacks.length) {
      S.stacks = first.concat(S.stacks.filter(s => !first.includes(s)));
      S.matches = { n: first.length, label: match.label };
    }
  }
  if (S.best && scored() && !S.matches) S.stacks = bestFirst(body.stacks);
  S.daySig = JSON.stringify(body);
  return queuedAt;
}
// The review reloads the day when it opens, so Lightroom's receipts (landed, conflict, missing)
// and "Your Lightroom flag won" are current, as on the iPhone (CullSessionModel.refresh). It
// waits up to 3 s for this day's taps to reach the PC first, and drops the answer if you
// decided something meanwhile or left. The cursor stays on the same stack.
let refreshSeq = 0;
S.edits = 0;
async function refreshDay() {
  const seq = ++refreshSeq, day = S.day && S.day.day, seen = S.edits;
  if (!day) return;
  const mine = () => qRead().some(it => it.day === day || (it.body && it.body.day === day));
  pump();
  for (let i = 0; i < 12 && mine(); i++) await sleep(250);
  let body;
  try { body = await getJSON('/m/api/day/' + dayPath(day)); } catch (_) { return; }
  if (seq !== refreshSeq || !S.day || S.day.day !== day || seen !== S.edits || JSON.stringify(body) === S.daySig) return;
  const lead = S.stacks[S.cursor] && S.stacks[S.cursor].lead;
  S.day = body;
  arrange(body);
  const i = S.stacks.findIndex(s => s.lead === lead);
  S.cursor = i >= 0 ? i : Math.max(0, Math.min(S.cursor, S.stacks.length - 1));
  if (S.screen === 'summary') draw();
}
async function openDay(day, match, body) {   // match: {ids, label} from a search, whose stacks go first
  const seq = ++openSeq;
  S.perfDay = performance.now();
  leaveDay();
  S.screen = 'loading'; draw();
  try { body = body || await getJSON('/m/api/day/' + dayPath(day)); }
  catch (e) {
    if (seq !== openSeq || S.screen !== 'loading') return;
    S.screen = 'error'; S.error = 'Could not load ' + day + ': ' + e.message; return draw();
  }
  if (seq !== openSeq || S.screen !== 'loading') return;   // you went back, or opened another day
  S.day = body; S.hist = S.hists.get(body.day) || []; S.picker = null; S.match = match || null;
  S.pre = { marks: new Map(), expanded: new Set(), scroll: 0, resume: 0 };
  const queuedAt = arrange(body);
  const p = body.progress;
  S.pass = 2;                       // one pass now; the server still records pass and position
  S.cursor = S.matches || !p ? 0 : Math.max(0, S.stacks.findIndex(s => s.id === p.cursor));
  if (!S.matches && queuedAt) {     // a position still in the queue is newer than the server's
    const i = queuedAt.lead != null ? S.stacks.findIndex(s => s.lead === queuedAt.lead) : -1;
    S.cursor = i >= 0 ? i : Math.max(0, S.stacks.findIndex(s => s.id === queuedAt.cursor));
  }
  const i = status(S.stacks[S.cursor]).done ? firstOpen(S.cursor) : S.cursor;
  if (i < 0) S.screen = 'summary'; else { S.cursor = i; S.screen = 'cull'; await loadShape(shown(S.stacks[i]), 1500); }
  if (seq !== openSeq) return;
  const hash = '#/day/' + dayPath(day);
  if (location.hash !== hash) history.replaceState(null, '', hash);
  draw();
}
// Send and Start over wait up to 10 s for queued taps for the days they operate on.
async function drained(days) {
  const waiting = () => qRead().some(it => !it.day || days.includes(it.day));
  pump();
  for (let i = 0; i < 40 && waiting(); i++) await sleep(250);
  return !waiting();
}
// A write that is not queued (Send, Start over): its answer, or an error to show.
async function writeNow(url, body) {
  const r = await write('POST', url, body);
  if (!r) throw new Error('no answer from the PC');
  const out = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(out.error || 'HTTP ' + r.status), { status: r.status });
  return out;
}
async function sendDay(btn) {
  const day = S.day.day;
  btn.disabled = true;
  if (!await drained([day])) { btn.disabled = false; return toast('This day still has changes waiting to save. Try sending again once they are saved.'); }
  let body;
  try { body = await writeNow('/m/api/day/' + dayPath(day) + '/send', {}); }
  catch (e) { btn.disabled = false; return toast(notSent(e)); }
  if (S.day?.day !== day) return;
  for (const d of Object.values(S.dec)) if (canSendDecision(d)) { d.state = 'queued'; delete d.resendable; }
  S.edits++;
  toast(body.queued ? 'Queued ' + body.queued + ' for Lightroom. On the Mac: Sync AI Cull Data.' : 'Nothing new to send.');
  draw();
}

// Start a day over: clears Culling Bay's decisions for it. Allowed until any of them reach
// Lightroom; rows already queued in the inbox are taken back out.
function resetAsk() {
  const ds = Object.values(S.dec), applied = ds.filter(d => d.state === 'landed' || d.state === 'conflict').length;
  const queued = ds.filter(d => d.state === 'queued').length;
  const el = $('#sheet');
  el.innerHTML = '<div class="sheet" role="dialog" aria-label="Start this day over">' + (applied
    ? '<p class="sh-q">Already in Lightroom</p><p class="sh-muted">' + applied + ' decision' + (applied > 1 ? 's' : '') +
      ' from this day reached Lightroom in a sync. Culling Bay can’t take ' + (applied > 1 ? 'them' : 'it') + ' back: change ' + (applied > 1 ? 'those photos' : 'that photo') + ' in Lightroom.</p>' +
      '<div class="sh-row"><button class="pb2" data-act="close-sheet">Close</button></div>'
    : '<p class="sh-q">Start ' + esc(dayTitle(S.day)) + ' over?</p><p class="sh-muted">Clears the ' + ds.length + ' decision' + (ds.length === 1 ? '' : 's') +
      ' you made in Culling Bay for this day' + (queued ? ', and takes the ' + queued + ' waiting for Lightroom back out of the inbox' : '') +
      '. Flags and stars you set in Lightroom aren’t touched. This can’t be undone.</p>' +
      '<div class="sh-row"><button class="pb2" data-act="close-sheet">Cancel</button><button class="pb2 danger" data-act="reset-do">Start over</button></div>') + '</div>';
  el.hidden = false;
  S.sheet = true;
}
async function resetDo(btn) {
  const day = S.day.day;
  btn.disabled = true;
  clearTimeout(progressT);                          // a position save still pending would bring the day back
  if (!await drained([day])) { btn.disabled = false; return toast('This day still has changes waiting to save. Try again once they are saved.'); }
  let body;
  try { body = await writeNow('/m/api/day/' + dayPath(day) + '/reset', {}); }
  catch (e) { btn.disabled = false; closeSheet(); return toast('Not reset: ' + e.message); }
  closeSheet();
  S.hist = []; S.hists.delete(day);                 // the day's taps are gone, so is their Undo
  await openDay(day);
  toast('Started over: cleared ' + body.cleared + (body.withdrawn ? ', took ' + body.withdrawn + ' back out of the inbox' : ''));
}

const isBurst = () => { const s = S.stacks[S.cursor]; return !!s && !s.merged && s.frames.length > 1; };
// openPicker, as the iPhone's CullPickerModel: Choose and P open a burst on its sharpest frame
// (the stack's lead; the strip shows the rest), Enter, B and a number key on the frame the card
// shows, and the focus check's Keep on the frame in focus (`at`, a frame id). A burst not yet
// decided opens with nothing ticked; coming back to a decided one, its kept frames start ticked,
// with their stars. Opening it decides nothing.
function openPicker(fromStart, at) {
  const s = S.stacks[S.cursor];
  if (!s || s.frames.length < 2) return;
  const picked = s.frames.filter(f => s.merged?.kind==='pano' ?
    ['hero','keep'].includes(frameMark(f)?.v) : isPick(S.dec[f.id])), rate = {};
  for (const f of picked) if (frameMark(f)?.stars) rate[f.id] = frameMark(f).stars;
  if (s.merged && !status(s).done) picked.push(s.frames[0]);
  const open = at != null ? at : fromStart ? s.lead : shown(s).id;
  S.picker = { from: inPre() ? S.screen : null, sel: new Set(picked.map(f => f.id)), view: Math.max(0, s.frames.findIndex(f => f.id === open)), rate };
  S.screen = 'picker';
  draw();
}

function closePicker() {
  S.screen = S.picker?.from || 'cull';
  S.picker = null;
  draw();
}

/* ---------------------------------------------------------------- input */
document.addEventListener('click', e => {
  const b = e.target.closest('[data-act]');
  if (!b || b.disabled) return;
  const a = b.dataset.act, s = S.stacks[S.cursor];
  if (a.startsWith('pre-')) return preAction(a, b.dataset);
  switch (a) {
    case 'compare-near': return inspectStacks(s, closest(s));
    case 'shot-order': case 'best-order':
      if (S.best === (a === 'best-order')) return;
      S.best = a === 'best-order';
      S.stacks = S.best ? bestFirst(S.day.stacks) : S.day.stacks;
      S.cursor = Math.max(0, firstOpen());
      saveProgress();
      return draw();
    case 'pano-inspect': return openFocus(s.lead,.5,.5);
    case 'pano-crop':
      if (panoFull.has(s.lead)) panoFull.delete(s.lead); else panoFull.add(s.lead);
      return draw();
    case 'weak-source': return openPicker(false,s.frames[+b.dataset.i].id);
    case 'pano-render': return panoRender(s);
    case 'open-day': {
      const f = S.like ? S.like.found : S.daySearch.trim() ? S.found : null, h = f && f.days.find(x => x.day === b.dataset.day);
      return openDay(b.dataset.day, h && h.match_ids.length ? { ids: h.match_ids, label: S.like ? 'photos like ' + S.like.name : '“' + S.daySearch.trim() + '”' } : null);
    }
    case 'q-clear': e.preventDefault(); return clearSearch();
    case 'details': return showDetails(frameById(+b.dataset.id));
    case 'like': return showLike(+b.dataset.id, b.dataset.name);
    case 'matches': return toast(S.matches.n + ' stack' + (S.matches.n === 1 ? '' : 's') + ' matched ' + S.matches.label + ', so they come first. The rest of the day follows.');
    case 'toggle-year': {
      const y = b.dataset.year;
      S.yearsOpen.has(y) ? S.yearsOpen.delete(y) : S.yearsOpen.add(y);
      store('cbm-years-open', [...S.yearsOpen]);
      $('#days-list').innerHTML = dayListHTML();
      return;
    }
    case 'jump-year': {
      const y = b.dataset.year;
      S.yearsOpen.add(y); store('cbm-years-open', [...S.yearsOpen]);
      $('#days-list').innerHTML = dayListHTML();
      const h = $('#year-' + CSS.escape(y)); if (h) h.scrollIntoView({ block: 'start' });
      return;
    }
    case 'day-view': S.dayView = b.dataset.v; store('cbm-dayview', S.dayView); S.daysScroll = 0; return draw();
    case 'days': return showDays();
    case 'choose': return openPicker(true);
    case 'star': {
      const n = +b.dataset.n;
      if (S.screen === 'picker') return rateFrame(n);
      return decide('keep', n);
    }
    case 'keep': case 'reject':
      if (S.screen === 'focus') {   // on a burst, Keep opens the picker on the frame in focus
        const at = S.focus.id;
        S.focus = null; S.screen = 'cull';
        return a === 'keep' && isBurst() ? openPicker(false, at) : decide(a);
      }
      return decide(a);
    case 'keep-all': return decide('all');
    case 'undo': return undo();
    case 'toggle-af':
      S.showAF = !S.showAF; store('cbm-show-af', S.showAF);
      document.documentElement.classList.toggle('hide-af', !S.showAF);
      document.querySelectorAll('.af-tgl').forEach(x => x.setAttribute('aria-pressed', S.showAF));
      return toast(S.showAF ? 'Showing the camera’s AF point' : 'AF point hidden');
    case 'toggle-blinkies':
      S.showBlinkies = !S.showBlinkies;
      return draw();
    case 'toggle-wipe':
      S.wipeOn = !S.wipeOn;
      return draw();
    case 'cycle-hud': {
      const order = ['off', 'compact', 'full'];
      S.hudMode = order[(order.indexOf(S.hudMode) + 1) % order.length];
      store('cbm-hud', S.hudMode);
      return draw();
    }
    case 'open-compare': return openCompare(defaultCompareConfig());
    case 'open-survey': return openSurvey();
    case 'loupe-af':
      S.loupeFace = null;
      loadCardExifAndFaces(S.screen === 'picker' ? s.frames[S.picker.view] : shown(s));
      return loadBand();
    case 'loupe-face': {
      const curF = S.screen === 'picker' ? s.frames[S.picker.view] : shown(s);
      const face = (FACES_CACHE.get(curF.id) || []).find(x => x.id === +b.dataset.face) || null;
      S.loupeFace = face;
      loadCardExifAndFaces(curF);
      return loadBand();
    }
    case 'close-sheet': return closeSheet();
    case 'close-focus': return closeFocus();
    case 'focus-step': return focusStep(+b.dataset.d);
    case 'back-review': S.returnToReview = false; S.screen = 'summary'; return draw();
    case 'review-open': {
      const fid = +b.dataset.id;
      const si = S.stacks.findIndex(st => st.frames.some(x => x.id === fid));
      if (si < 0) return;
      S.cursor = si;
      S.returnToReview = true;
      const st = S.stacks[si];
      if (st.frames.length > 1 && shown(st).id !== fid) return openPicker(false, fid);
      S.screen = 'cull';
      return draw();
    }
    case 'grid':                       // the toggle: into the grid, and back to where you were
      if (S.screen === 'grid') { S.screen = S.gridFrom || 'cull'; S.gridFrom = null; }
      else { S.gridFrom = S.screen; S.screen = 'grid'; }
      return draw();
    case 'grid-filter': S.gridFilter = b.dataset.f; return draw();
    case 'film-jump': S.returnToReview = false; S.cursor = +b.dataset.stack; S.screen = 'cull'; saveProgress(); return draw();
    case 'rail-focus': { const f = frameById(+b.dataset.id), sp = railSpot(f); return openFocus(f.id, sp[0], sp[1]); }
    case 'keys': return showKeys();
    case 'grid-open': S.cursor = +b.dataset.stack; S.gridFrom = null; S.screen = 'cull'; return draw();
    case 'reset-ask': return resetAsk();
    case 'reset-do': return resetDo(b);
    case 'picker': return openPicker();
    case 'close-picker': return closePicker();
    case 'view': return stripView(+b.dataset.i);
    case 'tick': return toggleFrame(s);
    case 'base-only': {
      const i = s.frames.findIndex(f => f.id === s.merged.hdr_value?.base_id);
      if (i < 1) return;
      S.picker.sel = new Set([s.frames[i].id]);
      return stripView(i);
    }
    case 'both': case 'merged-only': case 'raws-only': {
      const frames = a === 'both' ? s.frames : a === 'merged-only' ? s.frames.slice(0, 1) : s.frames.slice(1);
      S.picker.sel = new Set(frames.map(f => f.id));
      return draw();
    }
    case 'pk-keep': return savePicker(s);
    case 'pk-reject': return decide('reject');
    case 'drop': {
      const st = S.stacks[+b.dataset.stack], name = stem(shown(st).file);
      act('Dropped ' + name, st.frames.map(f => ({ id: f.id, flag: 'reject', note: '', via: 'card' })), { screen: 'summary' });
      toast('Dropped ' + name + ' · kept ' + keptCount() + ' of ' + budgetOf(), true);
      return draw();
    }
    case 'back-cull': { S.returnToReview = false; const i = firstOpen(S.cursor); if (i >= 0) S.cursor = i; S.screen = 'cull'; return draw(); }
    case 'look': {
      const ids = (S.rejectOrder || []).slice();
      S.large = { ids, i: Math.max(0, ids.indexOf(+b.dataset.id)) };
      S.screen = 'large';
      return draw();
    }
    case 'close-large': S.large = null; S.screen = 'summary'; return draw();
    case 'rescue': {
      const f = frameById(+b.dataset.id);
      const change = [{ id: f.id, flag: 'pick', note: '', via: 'rescue' }];
      act('Rescued ' + stem(f.file), change, { screen: 'summary' });
      toast('Rescued ' + stem(f.file) + clashNote(lrClashes(change), 0), true);
      return draw();
    }
    case 'send': return sendDay(b);
    case 'retry-paused': return retryPaused();
    case 'lost-ok': localStorage.removeItem(LOST); return showNet();
    case 'send-all': return openSendAll();
    case 'hdr-inspect': {
      const region = b.dataset.region;
      const target = s.merged.hdr_value.inspection[region];
      if (target) openFocus(s.lead, ...target, region === 'shadows' ? 2.5 : region === 'motion' ? 0 : -2);
      return;
    }
    case 'hdr-shift':
      S.focus.ev = Number(b.dataset.ev);
      return draw();
    case 'toggle-hdr-map': {
      const box = $('#stage .photo');
      if (!box) return;
      const active = b.classList.contains('active');
      box.querySelectorAll('.hdr-map-ov,.hdr-map-legend').forEach(el => el.remove());
      view.querySelectorAll('.hdr-map-btn').forEach(el => {
        el.classList.remove('active');
        el.setAttribute('aria-pressed', 'false');
      });
      if (active) return;
      const key = s.merged.hdr_value?.inspection?.key, clipped = b.dataset.mode === 'clipped';
      const ov = new Image(), legend = document.createElement('span');
      ov.className = 'hdr-map-ov';
      ov.alt = '';
      legend.className = 'hdr-map-legend';
      legend.textContent = 'Loading…';
      ov.onload = () => {
        legend.innerHTML = !key ? 'Preview estimate' : clipped
          ? '<i style="color:#ff7676">Base white</i><i style="color:#96b5ff">Deep shadows</i><i style="color:#ff89b6">Unresolved</i>'
          : '<i class="hi">Darker</i><i class="sh">Brighter</i><i style="color:#dca7ff">Protected</i>';
      };
      ov.onerror = () => { legend.textContent = 'Overlay unavailable'; };
      ov.src = '/m/api/hdr-map/' + b.dataset.hdrId + '?mode=' + (clipped ? 'clipped' : 'map') + hdrRevision(key);
      box.append(ov, legend);
      b.classList.add('active');
      b.setAttribute('aria-pressed', 'true');
      return;
    }
    case 'sa-tick': { const A = S.sendAll, d = b.dataset.day; if (A.sel.has(d)) A.sel.delete(d); else A.sel.add(d); return drawSendAll(); }
    case 'sa-all': {
      const A = S.sendAll, all = A.finished.concat(A.unfinished).map(x => x.d.day);
      A.sel = new Set(A.sel.size === all.length ? [] : all);
      return drawSendAll();
    }
    case 'sa-send': return sendAll();
  }
});
document.addEventListener('input', e => {
  if (e.target.id !== 'day-search') return;
  S.daySearch = e.target.value;
  S.like = null;
  runSearch();
});
document.addEventListener('keydown', onKey);
let releaseBase, compareTimer;
function setCompare0EV(active, btn) {
  clearTimeout(compareTimer);
  if (releaseBase) releaseBase();
  if (!active) return;
  const picture = $('#stage .photo > img'), button = btn || $('.compare-0ev');
  if (!picture || !button) return;
  const original = picture.src;
  const base = new Image();
  const box = picture.parentElement;
  const release = () => {
    picture.src = original;
    box.classList.remove('comparing');
    button.classList.remove('active');
    button.textContent = 'Hold 0 EV';
    releaseBase = null;
  };
  releaseBase = release;
  button.textContent = 'Loading…';
  base.onload = () => {
    if (!picture.isConnected || releaseBase !== release) return;
    picture.src = base.src;
    box.classList.add('comparing');
    button.classList.add('active');
    button.textContent = 'Base · 0 EV';
  };
  base.onerror = () => { if (releaseBase === release) button.textContent = 'Base unavailable'; };
  base.src = img(button.dataset.baseId, 'view') + hdrRevision(S.stacks[S.cursor].merged.hdr_value?.inspection?.key);
}
document.addEventListener('pointerdown', e => {
  const b = e.target.closest('.compare-0ev');
  if (b) { e.preventDefault(); setCompare0EV(true, b); return; }
  if (S.screen === 'cull' && !S.sheet && e.target.closest('#stage .photo') &&
      !e.target.closest('button,details') && $('.compare-0ev')) {
    compareTimer = setTimeout(() => setCompare0EV(true), 220);
  }
});
for (const ev of ['pointerup', 'pointercancel', 'pointerleave']) {
  document.addEventListener(ev, () => setCompare0EV(false));
}
window.addEventListener('blur', () => setCompare0EV(false));

function dayFromHash() {
  const m = location.hash.match(/^#\/day\/(.+)$/);
  try { return m && decodeURIComponent(m[1]); } catch (_) { return null; }
}
function route() {
  const day = dayFromHash();
  if (day) openDay(day); else showDays();
}
window.addEventListener('popstate', route);
if (linkedDay) openDay(linkedDay.day, null, linkedDay);
else route();
pump();
})();
