-- Quick syncs: lua5.1 lightroom-plugin/tests/test_quick.lua from the repo root.
-- A quick sync looks only at the shoots with something new, and has to leave every photo exactly as a
-- full one would. The last part checks that on random sequences of changes.
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Auto = require 'Auto'
local Core = require 'CullCore'
local Sync = require 'Sync'
local files = import 'LrFileUtils'

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then passed = passed + 1
    else
        failed = failed + 1
        print(string.format('FAIL %s: got %q, expected %q', name, tostring(got), tostring(want)))
    end
end
local function write(path, data)
    local file = assert(io.open(path, 'wb')); assert(file:write(data)); assert(file:close())
end
local function read(path)
    local file = io.open(path, 'rb')
    if not file then return nil end
    local data = file:read('*a'); file:close()
    return data
end

local LIB = '/Volumes/Passport/Pictures/2026/'
local function world()
    local root = F.scratchName()
    os.remove(root)
    files.createDirectory(root .. '/inbox')
    return { inbox = root .. '/inbox', synced = root .. '/synced.tsv', photos = {} }
end
local function enter(w)
    Sync.INBOX, Sync.SYNCED, F.catalog.photos = w.inbox, w.synced, w.photos
end
-- One dashboard sync. Returns the last event, and what it cost.
local function sync(w, quick)
    enter(w)
    local all, reads, writes, posts = F.allPhotoReads or 0, F.keywordReads, F.writes, #F.http.posts
    Sync.checkAndOffer({}, { interactive = false, quick = quick,
        remote = { job_id = 'j', token = 't', port = 18793 } })
    local last = F.http.posts[#F.http.posts].body
    assert(#F.http.posts > posts)
    return { event = last:match('"event":"(%a+)"'), body = last, all = (F.allPhotoReads or 0) - all,
             reads = F.keywordReads - reads, writes = F.writes - writes }
end
local function put(w, name, header, rows)
    write(w.inbox .. '/' .. name, (header and header .. '\n' or '') .. table.concat(rows, '\n') .. (#rows > 0 and '\n' or ''))
end
local function people(w, ...) put(w, Core.PEOPLE_FILE, Core.PEOPLE_HEADER, { ... }) end
local function decide(w, ...) put(w, Core.DECISIONS_FILE, Core.DECISIONS_HEADER, { ... }) end
local function lastReadback(w)
    local p = io.popen('ls "' .. w.inbox .. '/applied/" | grep catalog | tail -1'); local name = p:read('*l'); p:close()
    local n, text = 0, read(w.inbox .. '/applied/' .. name)
    for line in text:gmatch('[^\n]+') do if line:sub(1, 1) ~= '#' then n = n + 1 end end
    return n, text
end

-- Quick syncs are part of the automatic sync, which the agent's token file switches on.
Auto.TOKEN_FILE = F.scratchName()
write(Auto.TOKEN_FILE, 'local-token_1\n')

-- the record ------------------------------------------------------------------------------------
local text = Core.syncedText('/c.lrcat', { B = 2, A = 0 }, '#people v1\nA\tx\tPat\n')
local back = Core.parseSynced(text, '/c.lrcat')
eq('record: people come back whole', back.people, '#people v1\nA\tx\tPat\n')
eq('record: waiting shoots', back.waiting.A .. '/' .. back.waiting.B, '0/2')
eq('record: another catalog is no record', Core.parseSynced(text, '/d.lrcat'), nil)
eq('record: nothing is no record', Core.parseSynced(nil, '/c.lrcat'), nil)
eq('record: garbage is no record', Core.parseSynced('hello\n', '/c.lrcat'), nil)
local function names(set) local l = {}; for k in pairs(set) do l[#l + 1] = k end; table.sort(l); return table.concat(l, ',') end
eq('changed: same text', names(Core.changedPeopleFolders('a\tb\tc\n', 'a\tb\tc\n')), '')
eq('changed: edited, added and removed rows; line ends and order do not count',
    names(Core.changedPeopleFolders('A\t1\tPat\nB\t1\tPat\nC\t1\tPat\nE\t1\tSam\n',
        '#people v1\r\nE\t1\tSam\r\nA\t1\tSam\nB\t1\tPat\nD\t1\tPat\n')), 'A,C,D')

-- one shoot at a time -----------------------------------------------------------------------------
local w = world()
local A1, A2 = F.photo(LIB .. 'A/1.ARW'), F.photo(LIB .. 'A/2.ARW')
local B1, B2 = F.photo(LIB .. 'B/1.ARW'), F.photo(LIB .. 'B/2.ARW')
local C1 = F.photo(LIB .. 'C/1.ARW')
w.photos = { A1, A2, B1, B2, C1 }
people(w, 'A\t1.ARW\tPat', 'B\t1.ARW\tSam')
local r = sync(w, true)
eq('no record yet: looks at everything', r.all, 1)
eq('no record yet: applies', r.event, 'completed')
eq('no record yet: names on', A1.keywords['People > Pat'] and B1.keywords['People > Sam'], true)
eq('no record yet: reads back everything', lastReadback(w), 5)

r = sync(w, true)
eq('nothing new', r.event, 'nothing')
eq('nothing new: photo list not read', r.all, 0)
eq('nothing new: no keywords read', r.reads, 0)
eq('nothing new: nothing written', r.writes, 0)

decide(w, 'A\t2.ARW\tpick\t3\t')
r = sync(w, true)
eq('a cull: applied', r.event == 'completed' and A2.pickStatus == 1 and A2.rating == 3, true)
eq('a cull: says it was quick', r.body:find('"quick":true', 1, true) ~= nil, true)
eq('a cull: photo list not read', r.all, 0)
eq('a cull: keywords only in its shoot', r.reads, 1)
local n, rows = lastReadback(w)
eq('a cull: reads back its shoot only', n, 2)
eq('a cull: ... with the new flag', rows:find('A\t2.ARW\t1\t3\tphone\tphone', 1, true) ~= nil, true)
eq('a cull: filed', read(w.inbox .. '/' .. Core.DECISIONS_FILE), nil)

put(w, Core.ADD_FILE, Core.ADD_HEADER, { 'A\t1.ARW' })
r = sync(w, true)
eq('a photo asked for: looks at its shoot only', r.event .. r.all, 'completed0')
eq('a photo asked for: reads the shoot back', (lastReadback(w)), 2)
eq('a photo asked for: filed', read(w.inbox .. '/' .. Core.ADD_FILE), nil)

A1.keywords['People > Pat'], A1.kwObjs['People > Pat'] = nil, nil
people(w, 'A\t1.ARW\tPat', 'B\t1.ARW\tSam|Alex')
r = sync(w, true)
eq('a new name: on', B1.keywords['People > Alex'], true)
eq('a new name: other shoots are not looked at', A1.keywords['People > Pat'], nil)
eq('a new name: nor listed', r.all, 0)
people(w, 'A\t1.ARW\tPat', 'B\t1.ARW\t')
sync(w, true)
eq('a name taken off', B1.keywords['People > Sam'] or B1.keywords['People > Alex'], nil)

-- the menu still does everything, including putting back a name you took off by hand
enter(w)
decide(w, 'C\t1.ARW\treject\t\t')
local all = F.allPhotoReads
Sync.checkAndOffer({})
eq('menu: looks at everything', F.allPhotoReads - all, 1)
eq('menu: puts the name back', A1.keywords['People > Pat'], true)
eq('menu: the quick sync after it finds nothing', sync(w, true).event, 'nothing')

-- photos Lightroom does not have yet ----------------------------------------------------------------
people(w, 'A\t1.ARW\tPat', 'B\t1.ARW\t', 'B\t9.ARW\tKim', 'N\t1.ARW\tKim')
eq('early names: nothing to do yet', sync(w, true).event, 'nothing')
eq('early names: and not looked at again', sync(w, true).event, 'nothing')
local B9, N1 = F.photo(LIB .. 'B/9.ARW'), F.photo(LIB .. 'N/1.ARW')
w.photos[#w.photos + 1] = B9
r = sync(w, true)
eq('early names: on once the photo arrives', B9.keywords['People > Kim'], true)
eq('early names: without listing every photo', r.all, 0)
w.photos[#w.photos + 1] = N1
sync(w, true)
eq('early names: also in a shoot that was not there at all', N1.keywords['People > Kim'], true)
eq('early names: settled', read(w.synced):find('#waiting', 1, true), nil)

put(w, Core.AI_FILE, nil, { 'C\t1.ARW\t\tSea\tA wave.', 'C\t7.ARW\t\tSea\tLater.', 'Z\t1.ARW\t\tSea\tFar later.' })
r = sync(w, true)
eq('early captions: the others go on', C1.caption, 'A wave.')
eq('early captions: these wait', select(2, read(w.inbox .. '/' .. Core.WAITING_FILE):gsub('\n', '')), 2)
eq('early captions: nothing to do until something arrives', sync(w, true).event, 'nothing')
local C7 = F.photo(LIB .. 'C/7.ARW')
w.photos[#w.photos + 1] = C7
sync(w, true)
eq('early captions: on once the photo arrives', C7.caption, 'Later.')
eq('early captions: the other shoot still waits', read(w.inbox .. '/' .. Core.WAITING_FILE), 'Z\t1.ARW\t\tSea\tFar later.\n')

-- when it has to look at everything, or must not move the record ----------------------------------------
F.catalog.path = '/Users/test/Lightroom/Other.lrcat'
eq('another catalog: everything', sync(w, true).all, 1)
F.catalog.path = '/Users/test/Lightroom/Test.lrcat'
eq('and back: everything', sync(w, true).all, 1)
put(w, Core.REPAIR_FILE, Core.REPAIR_HEADER, { 'C\t1.ARW\tA sentence.' })
eq('caption repairs: everything', sync(w, true).all, 1)
eq('without quick: everything', sync(w, false).all, 1)

local before = read(w.synced)
write(w.inbox .. '/' .. Core.PEOPLE_FILE, 'half a fi')
decide(w, 'A\t1.ARW\tpick\t\t')
sync(w, true)
eq('broken people.tsv: culls still land', A1.pickStatus, 1)
eq('broken people.tsv: the record stays', read(w.synced), before)
people(w, 'A\t1.ARW\tPat|Kim', 'B\t1.ARW\t', 'B\t9.ARW\tKim', 'N\t1.ARW\tKim')
decide(w, 'A\t1.ARW\tnone\t\t')
F.progressCanceled = true
before = read(w.synced)
eq('canceled', sync(w, true).event, 'failed')
eq('canceled: the record stays', read(w.synced), before)
F.progressCanceled = false
sync(w, true)
eq('canceled: the next one finishes it', A1.keywords['People > Kim'] and A1.pickStatus, 0)

-- switched off (the default): a quick sync is a full one, and no record outlives it -------------------
os.remove(Auto.TOKEN_FILE)
eq('off: there is a record from before', read(w.synced) ~= nil, true)
decide(w, 'A\t1.ARW\tpick\t\t')
r = sync(w, true)
eq('off: looks at everything', r.all, 1)
eq('off: applies as always', A1.pickStatus, 1)
eq('off: does not call itself quick', r.body:find('"quick":true', 1, true), nil)
eq('off: the old record is gone', read(w.synced), nil)
eq('off: still everything', sync(w, true).all, 1)
eq('off: writes no record', read(w.synced), nil)
write(Auto.TOKEN_FILE, 'local-token_1\n')
eq('on again: starts with everything', sync(w, true).all, 1)
eq('on again: then quick', sync(w, true).all, 0)

-- merges ------------------------------------------------------------------------------------------
local lib = w.inbox .. '-lib/'
Sync.LIBRARY = lib
files.createDirectory(lib .. '2026/2026-10-01')
files.createDirectory(w.inbox .. '/merges/2026/2026-10-01')
files.createDirectory(w.inbox .. '/merges/2026/2026-10-02')
w.photos[#w.photos + 1] = F.photo(lib .. '2026/2026-10-01/S.ARW')
write(w.inbox .. '/merges/2026/2026-10-01/S-HDR.dng', 'HDR')
write(w.inbox .. '/merges/2026/2026-10-02/T-HDR.dng', 'HDR')          -- its shoot is not in Lightroom
r = sync(w, true)
eq('merge: imported', w.photos[#w.photos].path, lib .. '2026/2026-10-01/S-HDR.dng')
eq('merge: without listing every photo', r.all, 0)
eq('merge: reads back its shoot', lastReadback(w), 2)
r = sync(w, true)
eq('merge: the other one waits', r.event == 'nothing' and r.body:find('1 merged photo', 1, true) ~= nil, true)
files.delete(w.inbox .. '/merges/2026/2026-10-02/T-HDR.dng')

-- originals on the NAS that Lightroom does not have (2.7.1) -------------------------------------------
write(lib .. '2026/2026-10-01/N.ARW', 'raw')
decide(w, '2026-10-01\tN.ARW\tpick\t4\t')
r = sync(w, true)
local added = w.photos[#w.photos]
eq('NAS original: added and culled', added.path:match('[^/]+$') .. added.pickStatus .. added.rating, 'N.ARW14')
eq('NAS original: without listing every photo', r.all, 0)
eq('NAS original: once', sync(w, true).event, 'nothing')
local many = {}
for i = 1, 41 do
    write(lib .. '2026/2026-10-01/M' .. i .. '.ARW', 'raw')
    many[i] = '2026-10-01\tM' .. i .. '.ARW\tpick\t\t'
end
decide(w, unpack(many))
local had, waitingFile = #w.photos, read(w.inbox .. '/' .. Core.DECISIONS_FILE)
r = sync(w, true)
eq('41 NAS originals: asks first', r.event == nil and r.body:find('"event":"approval_required"', 1, true) ~= nil, true)
eq('41 NAS originals: adds nothing', #w.photos, had)
eq('41 NAS originals: the culls stay', read(w.inbox .. '/' .. Core.DECISIONS_FILE), waitingFile)
files.delete(w.inbox .. '/' .. Core.DECISIONS_FILE)

-- random changes: a quick world and a full world have to stay the same --------------------------------
local seed = tonumber(os.getenv('SEED')) or os.time()
math.randomseed(seed)
local pick = function(list) return list[math.random(#list)] end
local SHOOTS, PEOPLE = { 'P', 'Q', 'R', 'S', 'T' }, { 'Pat', 'Sam', 'Alex', 'Kim' }
local function state(world_)
    local out = {}
    for _, p in ipairs(world_.photos) do
        local kws = {}
        for k in pairs(p.keywords) do kws[#kws + 1] = k end
        table.sort(kws)
        out[#out + 1] = table.concat({ p.path, tostring(p.virtual), p.pickStatus, tostring(p.rating), p.caption,
            table.concat(kws, '|'), tostring(p.props.peopleSet), tostring(p.props.aiCaption),
            tostring(p.props.cullFlag), tostring(p.props.cullStars) }, ' ; ')
    end
    return table.concat(out, '\n')
end
local quickLists, rounds = 0, 0
for _ = 1, 40 do
    local q, f = world(), world()
    local names_ = {}                                   -- people.tsv as Culling Bay holds it
    local function both(fn) fn(q); fn(f) end
    local function addPhoto(folder, file, virtual)
        both(function(x) x.photos[#x.photos + 1] = F.photo(LIB .. folder .. '/' .. file, { virtual = virtual }) end)
    end
    for _, s in ipairs({ 'P', 'Q', 'R' }) do for i = 1, 3 do addPhoto(s, i .. '.ARW') end end
    local have = {}
    for _ = 1, 12 do
        for _ = 1, math.random(0, 3) do
            local s, file = pick(SHOOTS), math.random(6) .. (math.random(5) == 1 and '.JPG' or '.ARW')
            local op = math.random(5)
            if op == 1 then
                local set = {}
                for _, person in ipairs(PEOPLE) do if math.random(3) == 1 then set[#set + 1] = person end end
                names_[s .. '\t' .. file] = table.concat(set, '|')
            elseif op == 2 then
                local row = table.concat({ s, file, pick({ 'pick', 'reject', 'none' }), pick({ '', '1', '5' }), '' }, '\t')
                both(function(x) decide(x, row) end)
            elseif op == 3 then
                local row = table.concat({ s, file, '', pick({ 'Sea', 'Sky|Sun' }), 'Sentence ' .. math.random(9) .. '.' }, '\t')
                both(function(x) put(x, Core.AI_FILE, nil, { row }) end)
            elseif op == 4 and not have[s .. file] and not (tonumber(file:sub(1, 1)) <= 3 and s < 'S' and file:find('ARW')) then
                have[s .. file] = true
                addPhoto(s, file)
                if math.random(4) == 1 then addPhoto(s, file, true) end
            else                                           -- you flag one by hand
                local i, flag = math.random(#q.photos), pick({ 1, 0, -1 })
                both(function(x) x.photos[i].pickStatus = flag end)
            end
        end
        local rows_ = {}
        for key, set in pairs(names_) do rows_[#rows_ + 1] = key .. '\t' .. set end
        table.sort(rows_)
        both(function(x) people(x, unpack(rows_)) end)
        quickLists = quickLists + sync(q, true).all
        rounds = rounds + 1
        sync(f, false)
        local same = state(q) == state(f)
            and read(q.inbox .. '/' .. Core.WAITING_FILE) == read(f.inbox .. '/' .. Core.WAITING_FILE)
            and read(q.inbox .. '/' .. Core.DECISIONS_FILE) == read(f.inbox .. '/' .. Core.DECISIONS_FILE)
            and read(q.inbox .. '/' .. Core.AI_FILE) == read(f.inbox .. '/' .. Core.AI_FILE)
        eq('random (SEED=' .. seed .. '): quick equals full', same, true)
        if not same and failed < 3 then print('QUICK\n' .. state(q) .. '\nFULL\n' .. state(f)) end
    end
    os.execute('rm -rf "' .. q.inbox:gsub('/inbox$', '') .. '" "' .. f.inbox:gsub('/inbox$', '') .. '"')
end
eq('random: all but the first sync of each world were quick', quickLists, 40)
eq('random: rounds', rounds, 480)

os.execute('rm -rf "' .. w.inbox:gsub('/inbox$', '') .. '"')
os.remove(Auto.TOKEN_FILE)
print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
