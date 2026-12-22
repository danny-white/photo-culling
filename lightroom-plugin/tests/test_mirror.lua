-- Smart Picked -> Picked mirror (Mirror.lua, DAN-427) on the fake SDK. Run from the repo root:
--   lua5.1 lightroom-plugin/tests/test_mirror.lua
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Mirror = require 'Mirror'
local Sync = require 'Sync'

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then passed = passed + 1
    else failed = failed + 1; print(string.format('FAIL %s\n  got:  %q\n  want: %q', name, tostring(got), tostring(want))) end
end

local DIR = '/Volumes/Passport/Pictures/2026/2026-10-01/'
local catalog = F.catalog
local all, smart, picked

local function reset(n, pickedIdx)
    all = {}
    for i = 1, n do all[i] = F.photo(DIR .. string.format('DSC%05d.ARW', i), { pickStatus = 1, rating = i % 4 }) end
    smart = F.collection('Smart Picked', { smart = true, photos = { unpack(all) } })
    picked = F.collection('Picked', { photos = {} })
    for _, i in ipairs(pickedIdx or {}) do picked.photos[#picked.photos + 1] = all[i] end
    catalog.photos = all
    catalog.rootCollections = { smart, picked }
    catalog.rootSets = {}
    F.writes, F.collectionAdds, F.collectionRemoves, F.writeTimeouts = 0, 0, 0, {}
    F.dialog.confirms, F.dialog.messages, F.dialog.answers = {}, {}, {}
    F.writeBusy = false
end
local function members(c)
    local t = {}
    for _, p in ipairs(c.photos) do t[p.path:match('([^/]+)$')] = true end
    return t
end
local function count(c) local n = 0; for _ in pairs(members(c)) do n = n + 1 end; return n end

-- adds -----------------------------------------------------------------------------------------
reset(5, { 1 })
local r = Mirror.reconcile(catalog, {})
eq('ok', r.ok, true)
eq('added 4', r.added, 4)
eq('removed 0', r.removed, 0)
eq('picked now has all five', count(picked), 5)

-- idempotent: a second run, and a third, change nothing ---------------------------------------------
local writes = F.writes
for _ = 1, 2 do
    r = Mirror.reconcile(catalog, {})
    eq('repeat added', r.added, 0)
    eq('repeat removed', r.removed, 0)
end
eq('repeat writes nothing', F.writes, writes)
eq('summary of an equal pair', Mirror.summary(r), 'Picked already matches Smart Picked.')

-- removes: unpicked leaves Picked, never leaves the catalog ----------------------------------------
all[2].pickStatus = 0
smart.photos = { all[1], all[3], all[4], all[5] }
r = Mirror.reconcile(catalog, {})
eq('removed 1', r.removed, 1)
eq('left Picked', members(picked)['DSC00002.ARW'], nil)
eq('still in the catalog', #catalog.photos, 5)
eq('flag untouched', all[2].pickStatus, 0)
eq('rating untouched', all[2].rating, 2)
eq('other four stay', count(picked), 4)

-- added and removed in one run ---------------------------------------------------------------------
all[2].pickStatus = 1
all[1].pickStatus = 0
smart.photos = { all[2], all[3], all[4], all[5] }
r = Mirror.reconcile(catalog, {})
eq('swap added', r.added, 1)
eq('swap removed', r.removed, 1)
eq('swap result', count(picked), 4)
eq('swap has the new one', members(picked)['DSC00002.ARW'], true)

-- a duplicate in either list is one photo ---------------------------------------------------------
reset(3)
smart.photos = { all[1], all[1], all[2] }
picked.photos = { all[2], all[2] }
r = Mirror.reconcile(catalog, {})
eq('dedupe added', r.added, 1)
eq('dedupe removed', r.removed, 0)

-- never creates, renames or deletes a collection -----------------------------------------------------
reset(3)
Mirror.reconcile(catalog, {})
eq('collections unchanged', #catalog.rootCollections, 2)

-- guards ------------------------------------------------------------------------------------------
reset(40)
picked.photos = { unpack(all) }
smart.photos = {}                       -- looks like a catalog still loading
r = Mirror.reconcile(catalog, {})
eq('empty source: ok', r.ok, true)
eq('empty source: nothing removed', r.removed, 0)
eq('empty source: Picked intact', count(picked), 40)
eq('empty source: says why', r.skippedRemoval ~= nil, true)
eq('empty source: summary mentions it', Mirror.summary(r):find('Removals held back', 1, true) ~= nil, true)

reset(100)
picked.photos = { unpack(all) }
smart.photos = { unpack(all, 1, 60) }    -- 40 of 100 would leave: above 25 and above a quarter
r = Mirror.reconcile(catalog, {})
eq('mass removal held (auto)', count(picked), 100)
eq('mass removal reported', r.skippedRemoval ~= nil, true)
eq('auto run asked nobody', #F.dialog.confirms, 0)
F.dialog.answers = { 'cancel' }
r = Mirror.reconcile(catalog, { interactive = true })
eq('manual run asked', #F.dialog.confirms, 1)
eq('declined: still held', count(picked), 100)
F.dialog.answers = { 'ok' }
r = Mirror.reconcile(catalog, { interactive = true })
eq('accepted: removed', r.removed, 40)
eq('accepted: 60 left', count(picked), 60)
eq('accepted: photos all still in the catalog', #catalog.photos, 100)

reset(100)
picked.photos = { unpack(all) }
smart.photos = { unpack(all, 1, 90) }    -- 10 leave: a normal day, no guard
r = Mirror.reconcile(catalog, {})
eq('small removal goes through', r.removed, 10)

-- an approval given elsewhere (the dashboard) covers only the number the person saw ------------------
reset(100)
picked.photos = { unpack(all) }
smart.photos = { unpack(all, 1, 60) }
r = Mirror.reconcile(catalog, {})
eq('held count reported', r.held, 40)
r = Mirror.reconcile(catalog, { approveRemovals = 39 })
eq('more than approved stays held', count(picked), 100)
r = Mirror.reconcile(catalog, { approveRemovals = 40 })
eq('approved count goes through', count(picked), 60)
reset(40)
picked.photos = { unpack(all) }
smart.photos = {}
r = Mirror.reconcile(catalog, { approveRemovals = 40 })
eq('empty source cannot be approved', count(picked), 40)
eq('empty source offers nothing to approve', r.held, 0)

-- the collections it will not touch --------------------------------------------------------------
reset(3)
catalog.rootCollections = { smart }
r = Mirror.reconcile(catalog, {})
eq('no Picked: not ok', r.ok, false)
eq('no Picked: says so', r.error:find('no collection named "Picked"', 1, true) ~= nil, true)
eq('no Picked: no writes', F.writes, 0)

reset(3)
catalog.rootCollections = { smart, picked, F.collection('Picked') }
r = Mirror.reconcile(catalog, {})
eq('two Picked: not ok', r.ok, false)
eq('two Picked: no writes', F.writes, 0)

reset(3)
picked.smart = true
r = Mirror.reconcile(catalog, {})
eq('smart target: not ok', r.ok, false)
eq('smart target: no writes', F.writes, 0)

reset(3)
smart.smart = false
r = Mirror.reconcile(catalog, {})
eq('regular source: not ok', r.ok, false)

-- found inside collection sets --------------------------------------------------------------------
reset(3)
catalog.rootCollections = {}
catalog.rootSets = { F.collectionSet('2026', { collections = { picked }, sets = { F.collectionSet('x', { collections = { smart } }) } }) }
r = Mirror.reconcile(catalog, {})
eq('nested sets found', r.added, 3)

-- Lightroom busy: the automatic run gives up instead of waiting --------------------------------------
reset(3)
F.writeBusy = true
r = Mirror.reconcile(catalog, {})
eq('busy: nothing changed', count(picked), 0)
eq('busy: reported', r.queued, true)
eq('busy: auto run uses a timeout', type(F.writeTimeouts[1]), 'table')
eq('busy: summary', Mirror.summary(r), 'Lightroom was busy, nothing changed. Try again.')
F.writeBusy = false
r = Mirror.reconcile(catalog, {})
eq('next run catches up', count(picked), 3)

-- the index for Culling Bay -----------------------------------------------------------------------
local inbox = os.tmpname(); os.remove(inbox); os.execute('mkdir -p "' .. inbox .. '"')
Sync.INBOX, F.drive.inbox = inbox, inbox
F.now = 100
reset(3)
all[3].virtual, all[3].copyName, all[3].pickStatus = true, 'Copy 1', 1
all[1].captureTime = 0
picked.photos = { all[1], F.photo(DIR .. 'DSC09999.ARW', { pickStatus = 0 }) }   -- one unpicked straggler
r = { added = 0, removed = 0, source = smart, target = picked }
local ok, why = Mirror.writeIndex(Sync, catalog, r)
eq('index written', ok, true)
local lines = {}
for line in io.lines(inbox .. '/lr-index.tsv') do lines[#lines + 1] = line end
eq('header', lines[1], '#lr-index v1')
eq('generated is unix time', lines[2], '#generated\t' .. (100 + 978307200))
eq('mirror summary', lines[3], '#mirror\t0+ 0-')
eq('row count', #lines, 3 + 4)
local byFile = {}
for i = 4, #lines do local f = {}; for x in (lines[i] .. '\t'):gmatch('([^\t]*)\t') do f[#f + 1] = x end; byFile[f[2] .. f[7]] = f end
eq('capture time', byFile['DSC00001.ARW'][3], '2001-01-01T00:00:00')
eq('in both', byFile['DSC00001.ARW'][8], '11')
eq('virtual copy row', byFile['DSC00003.ARWCopy 1'][6], '1')
eq('straggler is only in Picked', byFile['DSC09999.ARW'][8], '01')
eq('straggler flag shown', byFile['DSC09999.ARW'][4], '0')
eq('no temp file left', io.open(inbox .. '/lr-index.tsv.tmp') == nil, true)

F.drive.mounted = false
os.remove(inbox .. '/lr-index.tsv')
ok, why = Mirror.writeIndex(Sync, catalog, r)
eq('Passport away: not written', ok, false)
eq('Passport away: no file', io.open(inbox .. '/lr-index.tsv') == nil, true)
F.drive.mounted = true

-- Mirror.run keeps the mirror result when only the index failed --------------------------------------
reset(3)
F.drive.mounted = false
local prefs = F.prefs
local res, indexed = Mirror.run(Sync, { interactive = false })
eq('run: mirrored', res.added, 3)
eq('run: index failed', indexed, false)
eq('run: last note says so', prefs.mirrorLast:find('index not written', 1, true) ~= nil, true)
F.drive.mounted = true

-- the periodic task --------------------------------------------------------------------------------
F.asyncTasks = {}
prefs.mirrorAuto = nil
eq('off: no loop', Mirror.startLoop(Sync), false)
eq('off: no task', #F.asyncTasks, 0)
dofile('lightroom-plugin/AICull.lrplugin/Init.lua')
eq('start-up with the setting off does nothing', #F.asyncTasks, 0)

reset(3)
prefs.mirrorAuto = true
prefs.mirrorInterval = nil
dofile('lightroom-plugin/AICull.lrplugin/Init.lua')
eq('on: start-up only queues a task', #F.asyncTasks, 1)
eq('on: and has not run anything yet', F.writes, 0)
F.sleeps = {}
F.onSleep = function(n)
    if #F.sleeps == 12 + 60 then prefs.mirrorAuto = false end   -- 60 s first wait, then one 300 s interval
end
F.asyncTasks[1]()
F.onSleep = nil
eq('first run only after 60 s', #F.sleeps >= 12, true)
eq('loop mirrored once Lightroom had settled', count(picked), 3)
eq('loop is bounded by the setting', #F.sleeps, 72)
eq('loop never asked anybody', #F.dialog.confirms, 0)

-- a second loop retires the first ------------------------------------------------------------------
reset(3)
F.asyncTasks = {}
prefs.mirrorAuto = true
Mirror.startLoop(Sync)
Mirror.startLoop(Sync)
F.sleeps = {}
F.onSleep = function() if #F.sleeps == 15 then prefs.mirrorAuto = false end end
F.asyncTasks[1]()                       -- the old loop sees a newer id and ends without running
eq('old loop did not mirror', count(picked), 0)
F.onSleep = nil

print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
