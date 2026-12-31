-- Run from the repo root with lua5.1 lightroom-plugin/tests/test_add_photos.lua.
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Core = require 'CullCore'
local Sync = require 'Sync'
local URL = require 'URLHandler'
local files = import 'LrFileUtils'

local folder = '2026-12-22 Shoot'
local root, inbox, shoot, decisions
local function put(path, data)
    local file = assert(io.open(path, 'wb'))
    assert(file:write(data))
    assert(file:close())
end
local function read(path)
    local file = io.open(path, 'rb')
    if not file then return nil end
    local data = file:read('*a')
    file:close()
    return data
end
local function contains(value, text)
    return value and value:find(text, 1, true) ~= nil
end
local function fresh()
    if root then os.execute('rm -rf "' .. root .. '"') end
    root = F.scratchName()
    os.remove(root)
    Sync.INBOX, Sync.LIBRARY = root .. '/inbox', root .. '/Pictures/'
    inbox = Sync.INBOX
    shoot = Sync.LIBRARY .. '2026/' .. folder .. '/'
    decisions = inbox .. '/' .. Core.DECISIONS_FILE
    files.createDirectory(inbox)
    files.createDirectory(shoot)
    F.drive.inbox, F.drive.mounted = inbox, true
    F.catalog.photos, F.http.posts, F.dialog.answers, F.dialog.details = {}, {}, {}, {}
    F.onAddPhoto, F.onYield, F.onSmartPreview, F.dialog.onConfirm = nil, nil, nil, nil
    F.progressCanceled, F.stampN = false, nil
    F.thumbnails, F.onThumbnail, F.onSleep = {}, nil, nil
end
local function row(file, flag, stars, version)
    local key = folder .. '\t' .. file
    local tag = version and ('#version\t' .. key .. '\t' .. version .. '\n') or ''
    return tag .. key .. '\t' .. flag .. '\t' .. (stars or '') .. '\t\n'
end
local function batch(rows)
    put(decisions, Core.DECISIONS_HEADER .. '\n' .. table.concat(rows))
end
local function original(file) put(shoot .. file, 'original ' .. file) end
local function remote(approve)
    F.http.posts = {}
    URL.URLHandler('lightroom://com.dannywhite.photocull.aicull/sync?job_id=test&token=test'
        .. (approve and '&approve=' .. approve or ''))
    return F.http.posts[#F.http.posts].body
end
local function report(kind)
    return read(string.format('%s/applied/20261010-1200%02d-%s.tsv', inbox, F.stampN, kind))
end
local function hasEvent(event, field)
    for _, post in ipairs(F.http.posts) do
        if contains(post.body, '"event":"' .. event .. '"') and contains(post.body, field) then return true end
    end
end

-- Empty catalog, flags and rating-only rows, pending and waiting AI, and People.
fresh()
for _, name in ipairs({ 'A-reject.ARW', 'B-stars.ARW', 'Y-neutral.ARW', 'Z-pick.ARW' }) do original(name) end
batch({ row('A-reject.ARW', 'reject'), row('B-stars.ARW', 'none', 4), row('Missing.ARW', 'pick'),
    row('Y-neutral.ARW', 'none'), row('Z-pick.ARW', 'pick', 5) })
put(inbox .. '/' .. Core.AI_FILE, folder .. '\tB-stars.ARW\t\tTrail\tOn the trail.\n')
put(inbox .. '/' .. Core.WAITING_FILE, folder .. '\tZ-pick.ARW\t\tLake\tEvening light.\n')
put(inbox .. '/' .. Core.PEOPLE_FILE, Core.PEOPLE_HEADER .. '\n' .. folder .. '\tZ-pick.ARW\tPat|Alex\n')
local previewCalls = 0
F.onSmartPreview = function(photo, inWrite)
    previewCalls = previewCalls + 1
    assert(not read(decisions), 'decisions should be archived before preview building')
    assert(contains(report('receipt'), 'Z-pick.ARW\tapplied\tpick'), 'receipt must precede previews')
    if photo.path == shoot .. 'A-reject.ARW' then return 'failed' end
    if photo.path == shoot .. 'Z-pick.ARW' and not inWrite then error('requires write access') end
    photo.smartPreview = { smartPreviewPath = photo.path .. '.smart-preview' }
    return 'created'
end
local done = remote()
assert(contains(done, '"event":"completed"') and contains(done, '"photos_added":3'), done)
assert(contains(done, 'Photos added from the NAS: 3') and contains(done, '1 Smart Preview(s) failed'), done)
local pick, reject, stars = unpack(F.catalog.photos)
assert(#F.catalog.photos == 3 and pick.path == shoot .. 'Z-pick.ARW', 'picks must be registered first')
assert(pick.pickStatus == 1 and pick.rating == 5 and pick.caption == 'Evening light.')
assert(pick.keywords.Lake and pick.keywords['People > Pat'] and pick.keywords['People > Alex'])
assert(reject.path == shoot .. 'A-reject.ARW' and reject.pickStatus == -1 and not reject.smartPreview)
assert(stars.path == shoot .. 'B-stars.ARW' and stars.pickStatus == 0 and stars.rating == 4)
assert(stars.keywords.Trail and stars.caption == 'On the trail.')
assert(read(pick.path) == 'original Z-pick.ARW' and read(reject.path) == 'original A-reject.ARW')
assert(pick.smartPreview and stars.smartPreview and previewCalls == 4, 'per-photo preview and write-access retry')
assert(hasEvent('progress', '"previews_processed":3'))
assert(#F.thumbnails == 2 and F.thumbnails[1] == pick and F.thumbnails[2] == stars, 'standard previews skip rejects')
assert(not contains(done, 'standard preview'), done)
assert(contains(report('receipt'), 'Missing.ARW\tmissing'))
assert(contains(report('catalog'), 'Z-pick.ARW\t1\t5'))
assert(read(inbox .. '/' .. Core.WAITING_FILE) == '')

-- A different volume, different folder and filename case, and a late manual import.
fresh()
original('Same.ARW')
original('Late.ARW')
local existing = F.photo('/Other/Archive/2026-12-22 shoot/sAME.arw')
local late = F.photo('/External/2026-12-22 SHOOT/LATE.arw')
F.catalog.photos = { existing }
batch({ row('Same.ARW', 'pick', 4), row('Late.ARW', 'reject') })
F.dialog.onConfirm = function() F.catalog.photos[#F.catalog.photos + 1] = late end
Sync.checkAndOffer({})
assert(#F.catalog.photos == 2 and existing.pickStatus == 1 and existing.rating == 4 and late.pickStatus == -1)
assert(contains(report('receipt'), 'Same.ARW\tapplied\tpick'))
assert(contains(report('catalog'), 'LATE.arw\t-1') and not late.smartPreview)

-- A truly missing row by itself still produces a receipt, including in an empty catalog.
fresh()
batch({ row('Missing.ARW', 'pick') })
done = remote()
assert(contains(done, '"photos_added":0') and contains(done, '"unmatched_phone_rows":1'))
assert(contains(report('receipt'), 'Missing.ARW\tmissing') and not read(decisions))

-- Failed adds keep their exact row/version and waiting AI. The rest of the batch completes.
fresh()
local version = string.rep('a', 32)
local bad = row('Bad.ARW', 'pick', 3, version)
local good = row('Good.ARW', 'reject', nil, string.rep('b', 32))
local ai = folder .. '\tBad.ARW\t\tTravel\tNext time.\n'
original('Bad.ARW')
original('Good.ARW')
batch({ bad, good })
put(inbox .. '/' .. Core.AI_FILE, ai)
F.onAddPhoto = function(path) if path == shoot .. 'Bad.ARW' then error('file could not be decoded') end end
done = remote()
assert(contains(done, '"photos_added":1') and contains(done, '"phone_rows_for_retry":1'), done)
assert(F.catalog.photos[1].pickStatus == -1)
assert(read(decisions) == Core.DECISIONS_HEADER .. '\n' .. bad)
assert(report(Core.DECISIONS_FILE:gsub('%.tsv$', '')) == Core.DECISIONS_HEADER .. '\n' .. good)
assert(not contains(report('receipt'), 'Bad.ARW') and contains(report('receipt'), 'Good.ARW\tapplied\treject'))
assert(read(inbox .. '/' .. Core.WAITING_FILE) == ai)
F.onAddPhoto = nil
done = remote()
assert(contains(done, '"photos_added":1') and F.catalog.photos[2].caption == 'Next time.')
assert(contains(report('receipt'), version) and not read(decisions))

-- A new Send during a partial import replaces the input snapshot. Keep the new Send byte-for-byte.
fresh()
original('Bad.ARW')
original('Good.ARW')
batch({ bad, good })
local replacement = Core.DECISIONS_HEADER .. '\n' .. bad .. row('New.ARW', 'pick', 5, version)
F.onAddPhoto = function(path)
    if path == shoot .. 'Bad.ARW' then error('bad file') end
    put(decisions, replacement)
end
done = remote()
assert(read(decisions) == replacement and contains(done, 'The inbox file changed during sync.'))
assert(F.catalog.photos[1].pickStatus == -1 and not report('cull-decisions'))

-- The NAS drops after one write batch. The first batch still gets its culls and the next
-- invocation applies and records the rest without adding a second copy of the first five.
fresh()
local rows = {}
for i = 1, 12 do
    local name = string.format('Photo%02d.ARW', i)
    original(name)
    rows[#rows + 1] = row(name, 'pick', 3, version)
end
batch(rows)
local snapshot = read(decisions)
F.onYield = function()
    if #F.catalog.photos == 5 then F.drive.mounted = false end
end
done = remote()
assert(#F.catalog.photos == 5 and contains(done, '"photos_added":5'), done)
assert(F.catalog.photos[5].pickStatus == 1 and F.catalog.photos[5].rating == 3)
assert(read(decisions) == snapshot and F.stampN == nil)
assert(contains(done, '"phone_rows_for_retry":7') and contains(done, '"unmatched_phone_rows":0'))
F.onYield, F.drive.mounted = nil, true
done = remote()
assert(#F.catalog.photos == 12 and contains(done, '"photos_added":7') and not read(decisions))

-- Approval holds the whole sync, including a phone decision for a photo already in Lightroom.
fresh()
local known = F.photo('/External/' .. folder .. '/Known.ARW')
F.catalog.photos = { known }
rows = { row('Known.ARW', 'reject') }
for i = 1, 42 do
    local name = string.format('Queue%02d.ARW', i)
    original(name)
    rows[#rows + 1] = row(name, 'pick')
end
local extra = table.remove(rows)
batch(rows)
snapshot = read(decisions)
local writes = F.writes
local held = remote()
assert(contains(held, '"event":"approval_required"') and contains(held, '"photos_to_add":41'))
assert(contains(held, '"estimated_seconds":230') and not hasEvent('ack', '"photos_to_add"'))
assert(F.writes == writes and read(decisions) == snapshot and not F.stampN and known.pickStatus == 0)
F.dialog.answers = { 'cancel' }
Sync.checkAndOffer({})
assert(contains(F.dialog.details[#F.dialog.details].text, '41 photo(s)'))
assert(contains(F.dialog.details[#F.dialog.details].text, '3 min 50 sec'))
assert(F.writes == writes and read(decisions) == snapshot)
rows[#rows + 1] = extra
batch(rows)
held = remote(41)
assert(contains(held, '"event":"approval_required"') and contains(held, '"photos_to_add":42'))
assert(F.writes == writes and #F.catalog.photos == 1)
done = remote(42)
assert(contains(done, '"photos_added":42') and known.pickStatus == -1 and #F.catalog.photos == 43)
assert(F.catalog.photos[43].smartPreview and not read(decisions))

-- Exactly 40 additions run without approval.
fresh()
local forty = {}
for i = 1, 40 do
    local name = string.format('Queue%02d.ARW', i)
    original(name)
    forty[#forty + 1] = row(name, 'pick')
end
batch(forty)
done = remote()
assert(contains(done, '"event":"completed"') and contains(done, '"photos_added":40') and not read(decisions))

-- Cancel during planning, during registration, and after the receipts have been published.
fresh()
batch(rows)
original('Queue01.ARW')
F.progressCanceled = 'Checking NAS originals'
assert(contains(remote(), 'Canceled in Lightroom while checking NAS originals') and #F.catalog.photos == 0)
F.progressCanceled = false
for i = 2, 7 do original(string.format('Queue%02d.ARW', i)) end
F.onYield = function() if #F.catalog.photos == 5 then F.progressCanceled = true end end
assert(contains(remote(), 'Canceled in Lightroom') and #F.catalog.photos == 5 and read(decisions))
F.onYield, F.progressCanceled = nil, false
F.onSmartPreview = function()
    F.progressCanceled = true
    return 'failed'
end
done = remote()
assert(contains(done, '"event":"completed"') and contains(done, '"photos_added":2') and not read(decisions))
assert(contains(done, '1 Smart Preview(s) were skipped') and contains(done, '2 standard preview(s) were skipped'))
assert(F.catalog.photos[5].pickStatus == 1 and F.catalog.photos[7].pickStatus == 1)

-- Standard previews: a late answer counts, an empty one and an SDK error are reported, and the
-- culls are applied either way.
local function picks(count)
    fresh()
    local list = {}
    for i = 1, count do
        local name = string.format('Std%02d.ARW', i)
        original(name)
        list[i] = row(name, 'pick')
    end
    batch(list)
end
picks(3)
local pendingCallback
F.onThumbnail = function(photo, callback)
    if photo.path:find('Std01', 1, true) then pendingCallback = callback
    elseif photo.path:find('Std02', 1, true) then callback(nil, 'no pixels')
    else error('SDK refused') end
end
F.onSleep = function() if pendingCallback then pendingCallback('jpeg'); pendingCallback = nil end end
done = remote()
assert(contains(done, '"photos_added":3') and contains(done, '2 standard preview(s) failed. no pixels'), done)
assert(not contains(done, 'skipped') and F.catalog.photos[3].pickStatus == 1 and not read(decisions))

-- A renderer that never answers costs two timeouts, not one per photo. Smart Previews still finish.
picks(5)
F.onThumbnail = function() end
done = remote()
assert(#F.thumbnails == 2 and contains(done, '"event":"completed"'), done)
assert(contains(done, '2 standard preview(s) failed.') and contains(done, '3 standard preview(s) were skipped'), done)
for _, photo in ipairs(F.catalog.photos) do assert(photo.smartPreview and photo.pickStatus == 1) end

-- Cancel while waiting for one ends the wait.
picks(2)
F.onThumbnail = function() F.progressCanceled = true end
done = remote()
assert(#F.thumbnails == 1 and contains(done, '2 standard preview(s) were skipped'), done)
assert(not contains(done, 'failed.') and not read(decisions))

-- Photos asked for by name are added whatever their flag, with no approval however many there are. A phone
-- decision for one of them applies in the same run.
local asked
local function ask(files_)
    asked = inbox .. '/' .. Core.ADD_FILE
    local lines = { Core.ADD_HEADER }
    for _, name in ipairs(files_) do lines[#lines + 1] = folder .. '\t' .. name end
    put(asked, table.concat(lines, '\n') .. '\n')
end
fresh()
local names = {}
for i = 1, 45 do
    names[i] = string.format('Ask%02d.ARW', i)
    original(names[i])
end
F.catalog.photos = { F.photo(shoot .. 'Ask45.ARW') }
ask(names)
batch({ row('Ask01.ARW', 'none', nil, version), row('Ask02.ARW', 'reject') })
done = remote()
assert(contains(done, '"event":"completed"') and contains(done, '"photos_added":44'), done)
assert(#F.catalog.photos == 45 and not read(asked) and not read(decisions))
local flags = {}
for _, photo in ipairs(F.catalog.photos) do flags[photo.path:match('[^/]+$')] = photo.pickStatus end
assert(flags['Ask01.ARW'] == 0 and flags['Ask02.ARW'] == -1 and flags['Ask03.ARW'] == 0)
assert(contains(report('receipt'), 'Ask01.ARW\tapplied\tnone') and not contains(report('receipt'), 'add_failed'))
assert(contains(report('catalog'), 'Ask44.ARW\t0\t0'), 'the report tells Culling Bay they are there')

-- Asked for, and already in Lightroom: nothing is added, but the report still goes, so the mark clears.
ask({ 'Ask45.ARW' })
done = remote()
assert(contains(done, '"photos_added":0') and contains(report('catalog'), 'Ask45.ARW') and not read(asked), done)

-- Photos asked for don't use up the approval for the others.
fresh()
rows, names = {}, {}
for i = 1, 41 do
    names[i] = string.format('Ask%02d.ARW', i)
    original(names[i])
    original(string.format('Pick%02d.ARW', i))
    rows[i] = row(string.format('Pick%02d.ARW', i), 'pick')
end
ask(names)
batch(rows)
held = remote()
assert(contains(held, '"event":"approval_required"') and contains(held, '"photos_to_add":41'), held)
assert(#F.catalog.photos == 0 and read(asked) and read(decisions))

-- One Lightroom refuses and one that is no longer on the NAS are reported and not tried for ever.
fresh()
original('Bad.ARW')
original('Good.ARW')
ask({ 'Bad.ARW', 'Deleted.ARW', 'Good.ARW' })
F.onAddPhoto = function(path) if path == shoot .. 'Bad.ARW' then error('file could not be decoded') end end
done = remote()
assert(contains(done, '"photos_added":1') and contains(done, '2 photo(s) could not be added to Lightroom'), done)
assert(contains(done, '"phone_rows_for_retry":0') and not read(asked) and not read(decisions))
local receiptText = report('receipt')
assert(receiptText:find('Bad%.ARW\tadd_failed\t[^\n]*file could not be decoded'), receiptText)
assert(contains(receiptText, 'Deleted.ARW\tadd_failed\tThe original is not on the NAS.'))
assert(not contains(receiptText, 'Good.ARW'))

-- A folder such as 2022/PNGs, whose place the plug-in can't work out from its name.
put(asked, Core.ADD_HEADER .. '\nPNGs\tIMG_1.png\n')
remote()
assert(contains(report('receipt'), 'PNGs\tIMG_1.png\tadd_failed\tIts folder name does not start with a year.'))

-- The NAS drops part way: what is left stays asked for, and the next sync finishes it.
fresh()
names = {}
for i = 1, 12 do
    names[i] = string.format('Ask%02d.ARW', i)
    original(names[i])
end
ask(names)
F.onYield = function() if #F.catalog.photos == 5 then F.drive.mounted = false end end
remote()
assert(#F.catalog.photos == 5 and read(asked))
F.onYield, F.drive.mounted = nil, true
done = remote()
assert(#F.catalog.photos == 12 and contains(done, '"photos_added":7') and not read(asked), done)

os.execute('rm -rf "' .. root .. '"')
print('NAS photo import tests passed')
