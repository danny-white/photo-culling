/* Culling Bay Gallery: the people in the photos. Who someone is, is Danny's answer; the PC files the
   rest and asks about the doubtful ones (review/PEOPLE.md, the routes in review/API.md).
     #/people        everyone with a name, then groups of faces without one
     #/person/<id>   someone's photos: gallery.js's grid under the header made here
     #/group/<key>   the same for a group nobody has named
     #/review/<id>   "Is this Alex?", and #/doubts/<id>, "Maybe not Alex?": a batch of faces at a time
     #/faces/<id>    every face filed under someone, to move or take off
   Actions are data-p attributes. The words follow the iPhone app (CullingBayCore's PeopleFormat). */
'use strict';
window.CBPeople = page => {
const { esc, api, plural, facePic, faceImg, ask, askName, toast, pickPerson, assign } = CB;
const $ = s => document.querySelector(s);
const main = $('#main');
const FACES = 200;   // Manage faces: a page of them

let cur = null;      // the route on screen: {kind, id, person or group, and what its page keeps}
let homeY = 0, last = '';
let pager = null, busy = false;

const first = p => p.name.split(/\s+/)[0];   // on buttons
const button = (act, text, cls) => '<button type="button" class="cb-btn' + (cls ? ' ' + cls : '') + '" data-p="' + act + '">' + esc(text) + '</button>';
const failed = e => toast(e.status === 404 ? 'That person or face isn’t there any more.' : 'Couldn’t save that: ' + e.message + '.');

function leave() {
  if (cur && cur.kind === 'people') homeY = window.scrollY;
  last = cur ? cur.kind : '';
  cur = null;
  if (pager) pager.disconnect();
}
// One change at a time. What went wrong is said in the toast.
async function run(fn) {
  if (busy) return false;
  busy = true;
  main.setAttribute('aria-busy', 'true');
  try { return await fn(); }
  catch (e) { failed(e); return false; }
  finally { busy = false; main.removeAttribute('aria-busy'); }
}
const goTo = hash => location.replace(hash);   // a page that no longer exists leaves no history entry

/* ---------------------------------------------------------------- pages without a photo grid */
async function show(r) {
  const live = page.live();
  cur = { kind: r.kind, id: r.arg };
  page.setTitle('People', 'Loading…');
  try {
    if (r.kind === 'people') return await home(live);
    const person = (await api('/m/api/people')).people.find(p => p.id === r.arg);
    if (!person) throw new Error('no such person');
    if (!live()) return;
    cur.person = person;
    if (r.kind === 'faces') await openFaces(live); else await nextBatch(live);
  } catch (e) {
    if (!live()) return;
    page.setTitle('People', '');
    main.innerHTML = '<div class="empty">' + (e.status === 404 && r.kind === 'people'
      ? 'People isn’t available at this address. Open Culling Bay on the home network or Tailscale.'
      : 'Couldn’t load that: ' + esc(e.message)) + '</div>';
  }
}

/* ---------------------------------------------------------------- everyone */
async function home(live) {
  const all = await api('/m/api/people');
  if (!live()) return;
  Object.assign(cur, all);
  page.setTitle('People', [plural(all.people.length, 'name'), all.faces_checked < all.photos_ok
    ? 'faces checked in ' + all.faces_checked.toLocaleString() + ' of ' + all.photos_ok.toLocaleString() + ' photos' : ''].filter(Boolean).join(' · '));
  main.innerHTML = '<input class="cb-input p-filter" type="search" autocomplete="off" placeholder="Filter names" aria-label="Filter names"><div id="p-home"></div>';
  const input = $('.p-filter');
  input.addEventListener('input', () => drawHome(input.value.trim().toLowerCase()));
  drawHome('');
  if (['person', 'group'].includes(last)) window.scrollTo(0, homeY);
}
function drawHome(q) {
  const people = cur.people.filter(p => p.name.toLowerCase().includes(q));
  const groups = cur.groups.filter(g => !q || (g.maybe && g.maybe.name.toLowerCase().includes(q)));
  const card = (href, cover, name, sub, extra) => '<a class="p-card" href="' + href + '">' + facePic(cover, 'large') +
    '<b>' + esc(name) + '</b><small>' + esc(sub) + '</small>' + (extra ? '<small class="p-todo">' + esc(extra) + '</small>' : '') + '</a>';
  $('#p-home').innerHTML =
    (people.length ? '<div class="p-cards">' + people.map(p => card('#/person/' + p.id, p.cover, p.name, plural(p.photos, 'photo'),
      p.suggestions ? p.suggestions.toLocaleString() + ' to review' : '')).join('') + '</div>'
      : '<div class="empty">' + (q ? 'No one is called that.' : cur.groups.length ? 'Nobody is named yet. Open a group below to name it.'
        : 'No faces have been grouped yet. That happens after the next import.') + '</div>') +
    (groups.length ? '<h2>Not named yet</h2><div class="p-cards">' + groups.map(g =>
      card('#/group/' + g.key, g.cover, g.maybe ? g.maybe.name + '?' : 'Unnamed', plural(g.photos, 'photo') + ' · ' + plural(g.days, 'day'))).join('') + '</div>' : '');
}

/* ---------------------------------------------------------------- someone's photos, or a group's */
// gallery.js draws the grid; this reads the photos and makes what goes above them.
async function photos(r, flags) {
  const live = page.live();
  const [body, all] = await Promise.all([api('/m/api/people/' + (r.kind === 'group' ? 'group/' : '') + r.arg + '?' + flags), api('/m/api/people')]);
  const person = r.kind === 'person' && (all.people.find(p => p.id === r.arg) || { id: r.arg, name: body.name });
  const group = r.kind === 'group' && (all.groups.find(g => g.key === r.arg) || { key: r.arg });
  if (live()) cur = { kind: r.kind, id: r.arg, person, group };
  if (person) return { ...body, title: person.name, head: personHead(person) };
  return { ...body, title: group.maybe ? 'Is this ' + group.maybe.name + '?' : 'Not named yet', head: body.total ? groupHead(group) : '' };
}
function personHead(p) {
  const link = (hash, text, cls) => '<a class="cb-btn' + (cls || '') + '" href="#/' + hash + '/' + p.id + '">' + esc(text) + '</a>';
  return '<section class="p-head">' + facePic(p.cover, 'large') + '<div>' +
    (p.suggestions || p.doubts ? '<p>' + (p.suggestions ? link('review', 'Review ' + plural(p.suggestions, 'suggestion'), ' pri') : '') +
      (p.doubts ? link('doubts', 'Maybe not ' + first(p) + '? Check ' + plural(p.doubts, 'face')) : '') + '</p>' : '') +
    '<p>' + button('rename', 'Rename…') + button('merge', 'Merge with…') + link('faces', 'Manage faces') + button('unname', 'Remove name…', 'danger') + '</p></div></section>';
}
function groupHead(g) {
  return '<section class="p-head">' + facePic(g.cover, 'large') + '<div>' +
    (g.maybe ? '<p>' + button('group-yes', 'Yes, this is ' + first(g.maybe), 'pri') + button('group-no', 'No') + '</p>' : '') +
    '<p>' + button('group-name', g.maybe ? 'Someone else…' : 'Add name…', g.maybe ? '' : 'pri') + button('group-hide', 'Not someone I know…', 'danger') + '</p></div></section>';
}

async function rename(p) {
  const name = await askName('Rename ' + p.name, p.name);
  if (!name || name === p.name) return;
  try { await api('/m/api/people/' + p.id, { name }); }
  catch (e) {
    if (e.status !== 409 || !e.person || e.person.id === p.id) throw e;
    return mergeInto(p, e.person, '“' + e.person.name + '” is already someone');
  }
  page.reload();
}
async function mergeInto(p, into, title) {
  if (!await ask(title || 'Merge ' + p.name + ' into ' + into.name + '?', 'Every photo of ' + p.name + ' becomes ' + into.name + '’s, and the name ' + p.name + ' goes away. This can’t be undone.', 'Merge into ' + first(into), true)) return;
  await api('/m/api/people/' + p.id + '/merge', { into: into.id });
  goTo('#/person/' + into.id);
  toast('Merged ' + p.name + ' into ' + into.name);
}
async function merge(p) {
  const choice = await pickPerson({ title: 'Merge ' + p.name + ' with…', exclude: p.id });
  if (choice) await mergeInto(p, choice.person);
}
async function unname(p) {
  if (!await ask('Remove the name ' + p.name + '?', 'The faces go back to groups without a name, and what you confirmed about ' + p.name + ' is forgotten. The photos stay. This can’t be undone.', 'Remove name', true)) return;
  await api('/m/api/people/' + p.id + '/delete', {});
  goTo('#/people');
  toast('Removed the name ' + p.name);
}
async function nameGroup(g) {
  const p = await assign('Who is this?', { group: g.key });
  if (p) { goTo('#/person/' + p.id); toast('Added to ' + p.name); }
}
async function groupIs(g) {
  const p = await api('/m/api/people/' + g.maybe.id + '/add', { group: g.key });
  goTo('#/person/' + p.id);
  toast('Added to ' + p.name);
}
async function groupIsNot(g) {
  await api('/m/api/faces', { group: g.key, action: 'not', person: g.maybe.id });
  await page.reload();
}
async function hideGroup(g) {
  if (!await ask('Hide these faces?', 'For strangers, and things that aren’t faces. They are hidden everywhere in Culling Bay; the photos stay. This can’t be undone.', 'Hide faces', true)) return;
  await api('/m/api/people/group/' + g.key + '/hide', {});
  goTo('#/people');
  toast('Hidden');
}

/* ---------------------------------------------------------------- "Not Alex", on photos */
const onPage = r => cur && cur.person && r.kind === 'person' && cur.id === r.arg ? { name: first(cur.person) } : null;

// Takes this person's faces in `tiles` off them. With "1 per burst" on, a tile stands for its whole
// burst, so the faces in the burst's other frames go too. True when something was changed.
const notInPhotos = (r, tiles, bursts) => run(async () => {
  const p = cur.person, ids = new Set(tiles.map(t => t.id));
  if (bursts) {
    const days = new Set(tiles.map(t => t.day).filter(Boolean));
    await pool([...days], async day => {
      let d;
      try { d = await api('/m/api/day/' + day.split('/').map(encodeURIComponent).join('/')); }
      catch (e) { if (e.status === 404) return; throw e; }
      for (const s of d.stacks) if (s.frames.some(f => tiles.some(t => t.id === f.id))) s.frames.forEach(f => ids.add(f.id));
    });
  }
  const faces = [], hit = new Set();
  await pool([...ids], async id => {
    for (const f of (await api('/m/api/photo/' + id + '/faces')).faces) if (f.person && f.person.id === p.id) { faces.push(f.id); hit.add(id); }
  });
  if (!faces.length) { toast('No face of ' + first(p) + '’s in ' + (tiles.length === 1 ? 'this photo' : 'these photos') + '. Use Details to fix it.'); return false; }
  await api('/m/api/faces', { faces, action: 'not', person: p.id });
  const rest = [...hit].filter(id => !tiles.some(t => t.id === id)).length;
  await page.reload();
  toast('Removed ' + first(p) + ' from ' + plural(hit.size, 'photo') + (rest ? ', ' + rest + ' of them in the same burst' + (tiles.length === 1 ? '' : 's') : ''), undoNot(p, faces));
  return true;
});
const undoNot = (p, faces) => () => run(async () => {
  await api('/m/api/people/' + p.id + '/add', { faces });
  toast('Put back');
  if (cur && cur.kind === 'faces') await openFaces(page.live()); else await page.reload();
});
async function pool(items, fn) {   // six requests at a time
  let i = 0;
  await Promise.all(Array.from({ length: Math.min(6, items.length) }, async () => { while (i < items.length) await fn(items[i++]); }));
}

/* ---------------------------------------------------------------- "Is this Alex?" and "Maybe not Alex?" */
// Every face starts as a yes; a click makes it a no. Confirm sends the batch and brings the next.
const isDoubts = () => cur.kind === 'doubts';
async function nextBatch(live) {
  const b = await api('/m/api/people/' + cur.id + '/' + (isDoubts() ? 'doubts' : 'suggestions'));
  if (!live()) return;
  Object.assign(cur, { faces: b.faces, groups: b.groups, no: new Set() });
  cur.tally = cur.tally || { yes: 0, no: 0 };
  drawBatch();
  window.scrollTo(0, 0);
}
function drawBatch() {
  const p = cur.person, left = Math.max(0, (isDoubts() ? p.doubts : p.suggestions) - cur.faces.length);
  page.setTitle(isDoubts() ? 'Maybe not ' + p.name + '?' : 'Is this ' + p.name + '?',
    cur.faces.length ? plural(cur.faces.length, 'face') + (left ? ', ' + left.toLocaleString() + ' more after these' : '') : '');
  const { yes, no } = cur.tally, done = yes + no ? yes.toLocaleString() + ' confirmed as ' + p.name + ', ' + no.toLocaleString() + ' not.' : '';
  main.innerHTML =
    (cur.groups.length ? '<h2>Groups that look like ' + esc(first(p)) + '</h2><ul class="p-groups">' + cur.groups.map(g =>
      '<li data-key="' + g.key + '"><a href="#/group/' + g.key + '">' + facePic(g.cover, 'large') + '<span>' + plural(g.photos, 'photo') + ' · ' + plural(g.days, 'day') + '</span></a>' +
      button('row-yes', 'Yes, ' + first(p), 'pri') + button('row-no', 'No') + '</li>').join('') + '</ul>' : '') +
    (cur.faces.length ? '<p class="note">Click any face that isn’t ' + esc(first(p)) + ', then confirm. ' + esc(done) + '</p>' +
      '<div class="p-faces p-review">' + cur.faces.map(f => faceTile(f, 'flip', true)).join('') + '</div>' +
      '<div class="p-bar"><span></span>' + button('all-no', 'None are ' + first(p)) + button('confirm', '', 'pri') + '</div>'
      : cur.groups.length ? '' : '<div class="empty"><p>' + (done ? 'All checked. ' + esc(done) : 'Nothing to check.') + '</p>' +
        '<a class="cb-btn" href="#/person/' + p.id + '">Back to ' + esc(p.name) + '</a></div>');
  paintBatch();
}
const faceTile = (f, act, on, cls) => '<div class="p-tile' + (cls || '') + '"><button type="button" class="p-face" data-p="' + act + '" data-id="' + f.id + '" aria-pressed="' + on + '" aria-label="Face ' + f.id + '">' +
  '<img src="' + faceImg(f.id) + '" alt="" loading="lazy"></button><button type="button" class="cb-link" data-p="photo" data-photo="' + f.photo + '">Show photo</button></div>';
function paintBatch() {
  if (!cur.faces.length) return;
  const no = cur.no.size, yes = cur.faces.length - no, name = first(cur.person);
  for (const b of main.querySelectorAll('.p-face')) b.setAttribute('aria-pressed', !cur.no.has(+b.dataset.id));
  $('[data-p=confirm]').textContent = !yes ? 'Confirm ' + no + ' as not ' + name : 'Confirm ' + yes + ' as ' + name + (no ? ', ' + no + ' not' : '');
  $('[data-p=all-no]').textContent = yes ? 'None are ' + name : 'All are ' + name;
}
async function confirmBatch() {
  const live = page.live(), no = [...cur.no], yes = cur.faces.map(f => f.id).filter(id => !cur.no.has(id));
  const person = await api('/m/api/people/' + cur.id + '/review', { yes, no });
  if (!live()) return;
  cur.person = person;
  cur.tally.yes += yes.length;
  cur.tally.no += no.length;
  await nextBatch(live);
}
async function answerRow(b, yes) {   // a group answered in the list; the marks on the faces below stay
  const live = page.live(), key = +b.closest('[data-key]').dataset.key;
  const person = yes ? await api('/m/api/people/' + cur.id + '/add', { group: key })
    : await api('/m/api/faces', { group: key, action: 'not', person: cur.id });
  if (!live()) return;
  cur.person = person;
  cur.groups = cur.groups.filter(g => g.key !== key);
  const y = window.scrollY;
  drawBatch();
  window.scrollTo(0, y);
  toast(yes ? 'Added to ' + person.name : 'Not ' + person.name);
}

/* ---------------------------------------------------------------- manage faces */
async function openFaces(live) {   // also after a change: the same number of faces, from the top of the list
  const want = Math.min(500, Math.max(FACES, (cur.faces || []).length));
  const [b, all] = await Promise.all([api('/m/api/people/' + cur.id + '/faces?offset=0&limit=' + want), api('/m/api/people')]);
  if (!live()) return;
  Object.assign(cur, { faces: b.faces, total: b.total, sel: new Set(), anchor: null, person: all.people.find(p => p.id === cur.id) || cur.person });
  const p = cur.person, y = window.scrollY;
  page.setTitle(p.name, plural(b.total, 'face'));
  main.innerHTML = !b.total ? '<div class="empty">' + esc(p.name) + ' has no faces left.</div>'
    : '<p class="note">The PC filed the outlined faces itself, least sure first. The rest you confirmed. Shift-click selects a range.</p>' +
      '<div class="p-faces" id="p-faces"></div><div id="p-more"></div>' +
      '<div class="p-bar" hidden><span id="p-n" role="status"></span>' + button('clear', 'Clear') + button('cover', 'Make cover') + button('move', 'Move to…') +
      button('not', 'Not ' + first(p)) + button('ignore', 'Not a face…', 'danger') + '</div>';
  if (!b.total) return;
  addFaces(b.faces);
  window.scrollTo(0, y);
  if (pager) pager.disconnect();
  pager = new IntersectionObserver(es => { if (es.some(e => e.isIntersecting)) moreFaces(live); }, { rootMargin: '800px' });
  pager.observe($('#p-more'));
}
const addFaces = list => $('#p-faces').insertAdjacentHTML('beforeend', list.map(f => faceTile(f, 'pick', false, f.how === 'auto' ? ' auto' : '')).join(''));
async function moreFaces(live) {
  if (cur.loading || cur.faces.length >= cur.total) return;
  const faces = cur.faces;
  cur.loading = true;
  try {
    const b = await api('/m/api/people/' + cur.id + '/faces?offset=' + faces.length + '&limit=' + FACES);
    if (!live() || cur.faces !== faces) return;   // left, or the list was read again meanwhile
    const have = new Set(faces.map(f => f.id)), fresh = b.faces.filter(f => !have.has(f.id));
    faces.push(...fresh);
    addFaces(fresh);
    $('#p-more').textContent = '';
    if (!b.faces.length) cur.total = faces.length;
  } catch (e) {
    if (live()) $('#p-more').innerHTML = '<p class="empty">Couldn’t load more: ' + esc(e.message) + '. ' + button('more', 'Try again') + '</p>';
    return;
  } finally { if (live()) cur.loading = false; }
  if (live() && $('#p-more').getBoundingClientRect().top < window.innerHeight + 800) moreFaces(live);   // still in reach: no new crossing to wait for
}
function pick(b, range) {
  const id = +b.dataset.id, at = cur.faces.findIndex(f => f.id === id);
  if (range && cur.anchor != null) {
    const [a, z] = [cur.anchor, at].sort((x, y) => x - y);
    for (const f of cur.faces.slice(a, z + 1)) cur.sel.add(f.id);
  } else {
    if (!cur.sel.delete(id)) cur.sel.add(id);
    cur.anchor = at;
  }
  paintPicked();
}
function paintPicked() {
  for (const b of main.querySelectorAll('.p-face')) b.setAttribute('aria-pressed', cur.sel.has(+b.dataset.id));
  $('.p-bar').hidden = !cur.sel.size;
  $('#p-n').textContent = cur.sel.size + ' selected';
  $('[data-p=cover]').hidden = cur.sel.size !== 1;
}
async function fixFaces(act) {
  const p = cur.person, faces = [...cur.sel], n = plural(faces.length, 'face'), live = page.live();
  let done, undo = null;
  if (act === 'cover') { await api('/m/api/people/' + p.id, { cover: faces[0] }); done = 'New cover for ' + p.name; }
  else if (act === 'move') {
    const to = await assign('Move ' + n + ' to…', { faces }, p.id);
    if (!to) return;
    done = 'Moved ' + n + ' to ' + to.name;
    undo = undoNot(p, faces);
  } else if (act === 'not') {
    await api('/m/api/faces', { faces, action: 'not', person: p.id });
    done = 'Took ' + n + ' off ' + p.name;
    undo = undoNot(p, faces);
  } else {
    if (!await ask('Hide ' + n + '?', 'For something that isn’t a face, or a stranger. Hidden everywhere in Culling Bay; the photos stay. This can’t be undone.', 'Hide', true)) return;
    await api('/m/api/faces', { faces, action: 'ignore' });
    done = 'Hidden';
  }
  if (live()) await openFaces(live);
  toast(done, undo);
}

/* ---------------------------------------------------------------- clicks and keys */
function showPhoto(id) {
  const d = CB.dialog('p-photo', 'The whole photo');
  d.innerHTML = '<button type="button" class="cb-x" aria-label="Close">×</button><img src="/m/api/img/' + id + '?s=view" alt="The photo this face is in">';
  d.querySelector('button').addEventListener('click', () => d.close());
  d.showModal();
}
const ACTIONS = {
  rename: () => rename(cur.person), merge: () => merge(cur.person), unname: () => unname(cur.person),
  'group-yes': () => groupIs(cur.group), 'group-no': () => groupIsNot(cur.group), 'group-name': () => nameGroup(cur.group), 'group-hide': () => hideGroup(cur.group),
  confirm: confirmBatch, 'row-yes': b => answerRow(b, true), 'row-no': b => answerRow(b, false),
  cover: () => fixFaces('cover'), move: () => fixFaces('move'), not: () => fixFaces('not'), ignore: () => fixFaces('ignore'),
};
function click(e) {   // true when it was one of these
  const b = e.target.closest('[data-p]');
  if (!b || !cur) return false;
  const act = b.dataset.p, id = +b.dataset.id;
  if (act === 'photo') showPhoto(b.dataset.photo);
  else if (act === 'flip') { if (!cur.no.delete(id)) cur.no.add(id); paintBatch(); }
  else if (act === 'all-no') { cur.no = new Set(cur.no.size < cur.faces.length ? cur.faces.map(f => f.id) : []); paintBatch(); }
  else if (act === 'pick') pick(b, e.shiftKey);
  else if (act === 'clear') { cur.sel.clear(); paintPicked(); }
  else if (act === 'more') moreFaces(page.live());
  else run(() => ACTIONS[act](b));
  return true;
}
function key(e) {   // Enter confirms a batch, from a face too (Space marks one)
  if (e.key !== 'Enter' || !cur || !cur.no || !cur.faces.length) return;
  if (e.target.closest('button, a') && !e.target.closest('.p-face')) return;
  e.preventDefault();
  if (!e.repeat) run(confirmBatch);
}

return { page: show, photos, onPage, notInPhotos, leave, click, key };
};
