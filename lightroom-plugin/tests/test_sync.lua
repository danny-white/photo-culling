-- End-to-end test of SyncAICull.lua against the fake SDK (fake_lr.lua), using the same two-run
-- kit as the scratch-catalog checklist (tests/kit, TESTING.md). Run from the repo root:
--   lua5.1 lightroom-plugin/tests/test_sync.lua
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Core = require 'CullCore'
local Sync = require 'Sync'

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then passed = passed + 1
    else failed = failed + 1; print(string.format('FAIL %s\n  got:  %q\n  want: %q', name, tostring(got), tostring(want))) end
end

local inbox = os.tmpname(); os.remove(inbox); os.execute('mkdir -p "' .. inbox .. '"')
Sync.INBOX, F.drive.inbox = inbox, inbox
local function copyRun(run)
    for _, name in ipairs({ 'pending.tsv', 'cull-decisions.tsv' }) do
        local src = io.open('lightroom-plugin/tests/kit/' .. run .. '/' .. name, 'rb')
        local out = io.open(inbox .. '/' .. name, 'wb'); out:write(src:read('*a')); src:close(); out:close()
    end
end
local function exists(p) local f = io.open(p); if f then f:close(); return true end; return false end
local function receipt(stampN)
    local t = {}
    for line in io.lines(inbox .. '/applied/20261010-12000' .. stampN .. '-receipt.tsv') do
        local _, fname, outcome = line:match('^([^\t]*)\t([^\t]*)\t([^\t]*)')
        if fname then t[fname .. ' ' .. outcome] = true end
    end
    return t
end

local DIR = '/Volumes/Passport/Pictures/2026/2026-10-01/'
local A = F.photo(DIR .. 'DSC05036.ARW')
local B = F.photo(DIR .. 'DSC05037.ARW')
local C = F.photo(DIR .. 'DSC05038.ARW', { pickStatus = 1 })            -- you picked it by hand
local D = F.photo(DIR .. 'DSC05039.ARW', { caption = 'My own caption.' }) -- you typed a caption
local E = F.photo(DIR .. 'DSC05040.ARW', { rating = 2 })                  -- you gave it 2 stars
local Fp = F.photo(DIR .. 'DSC05041.ARW')
local I = F.photo(DIR .. 'DSC05042.ARW')
local Bv = F.photo(DIR .. 'DSC05037.ARW', { virtual = true })             -- a virtual copy of B
F.catalog.photos = { A, B, C, D, E, Fp, I, Bv }
local NOTE = Core.NOTE_PREFIX .. 'DSC05037'

-- Run 1: a single offer. Apply keeps the untracked caption.
copyRun('run1')
F.dialog.answers = { 'ok' }
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')

eq('one confirmation including the untracked caption case', #F.dialog.confirms, 1)
eq('offer counts phone culls and AI matches', F.dialog.confirms[1],
    'Culling Bay has 5 phone culls and AI captions and keywords for 8 photos waiting. Apply now?')
eq('Apply button', F.dialog.details[1].action, 'Apply')
eq('Not now button', F.dialog.details[1].cancel, 'Not now')
eq('A rejected', A.pickStatus, -1)
eq('A caption: note over AI', A.caption, NOTE .. '\nTEST AI: A one.')
eq('A burst keyword', A.keywords['Cull > Burst reject'], true)
eq('A AI keyword', A.keywords['TEST-AI'], true)
eq('no colour label, though the file has one', A.label, '')
eq('B picked', B.pickStatus, 1)
eq('B hero stars', B.rating, 5)
eq('B virtual copy flag untouched', Bv.pickStatus, 0)
eq('B virtual copy gets AI caption', Bv.caption, 'TEST AI: B one.')
eq('C your pick kept', C.pickStatus, 1)
eq('C no note when your flag wins', C.caption, 'TEST AI: C one.')
eq('C no burst keyword', C.keywords['Cull > Burst reject'], nil)
eq('D your caption kept', D.caption, 'My own caption.')
eq('D marked yours', D.props.aiCaption, Core.YOURS)
eq('E picked', E.pickStatus, 1)
eq('E your stars kept', E.rating, 2)
eq('F AI caption', Fp.caption, 'TEST AI: F one.')
eq('I AI caption', I.caption, 'TEST AI: I one.')
eq('smart collection made', F.catalog.collections['Burst rejects, similar kept'] ~= nil, true)
local r1 = receipt(1)
eq('receipt: A applied', r1['DSC05036.ARW applied'], true)
eq('receipt: C your flag kept', r1['DSC05038.ARW your_flag_kept'], true)
eq('receipt: D caption left', r1['DSC05039.ARW caption_left'], true)
eq('receipt: E your stars kept', r1['DSC05040.ARW your_stars_kept'], true)
eq('receipt: NOTREAL missing', r1['NOTREAL.ARW missing'], true)
eq('inputs moved out of the inbox', exists(inbox .. '/pending.tsv') or exists(inbox .. '/cull-decisions.tsv'), false)
eq('pending.tsv kept in applied/', exists(inbox .. '/applied/20261010-120001-pending.tsv'), true)
eq('decisions kept in applied/', exists(inbox .. '/applied/20261010-120001-cull-decisions.tsv'), true)
local cat, catRows = {}, 0
for line in io.lines(inbox .. '/applied/20261010-120001-catalog.tsv') do
    if line:sub(1, 1) ~= '#' then
        catRows = catRows + 1
        local _, fname, rest = line:match('^([^\t]*)\t([^\t]*)\t(.*)$')
        cat[fname] = rest
    end
end
eq('catalog: one row per photo, virtual copy left out', catRows, 7)
eq('catalog: your own pick', cat['DSC05038.ARW'], '1\t0\tyou\t')
eq('catalog: a phone reject', cat['DSC05036.ARW'], '-1\t0\tphone\t')
eq('catalog: phone hero', cat['DSC05037.ARW'], '1\t5\tphone\tphone')
eq('catalog: phone pick, your stars', cat['DSC05040.ARW'], '1\t2\tphone\tyou')
eq('catalog: untouched', cat['DSC05041.ARW'], '0\t0\t\t')

-- Run 2: sync your edits and the second batch.
Fp.caption = Fp.caption .. ' Extra words.'
I.caption = 'TEST AI: I one, fixed by me.'
copyRun('run2')
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')

eq('one confirmation for the second run', #F.dialog.confirms, 2)
eq('A rescued to pick', A.pickStatus, 1)
eq('A note removed', A.caption, 'TEST AI: A one.')
eq('A burst keyword removed', A.keywords['Cull > Burst reject'], nil)
eq('B unchanged', B.pickStatus == 1 and B.rating == 5, true)
eq('C still yours', C.pickStatus, 1)
eq('D still yours, quietly', D.caption, 'My own caption.')
eq('F AI updated, your words kept', Fp.caption, 'TEST AI: F two. Extra words.')
eq('I edited sentence left alone', I.caption, 'TEST AI: I one, fixed by me.')
local r2 = receipt(2)
eq('receipt 2: I caption left', r2['DSC05042.ARW caption_left'], true)
eq('receipt 2: D not reported again', r2['DSC05039.ARW caption_left'], nil)
eq('receipt 2: C kept again', r2['DSC05038.ARW your_flag_kept'], true)

-- run 3: the phone file alone (the AI's pending.tsv already synced) must still be applied and moved
local only = io.open(inbox .. '/cull-decisions.tsv', 'wb')
only:write('#cull-decisions v1\n2026-10-01\tDSC05041.ARW\treject\t\t\n'); only:close()
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('decisions-only run applied', Fp.pickStatus, -1)
eq('decisions-only run moved its input', exists(inbox .. '/cull-decisions.tsv'), false)
eq('decisions-only input kept in applied/', exists(inbox .. '/applied/20261010-120003-cull-decisions.tsv'), true)

-- run 4: the launch offer (Startup.lua). Two shoots' rows wait; the catalog finds them by folder,
-- without a selection. "Not now" leaves everything waiting; "Apply" runs the sync on them.
local O1 = F.photo('/Volumes/Passport/Pictures/2026/2026-10-02/DSC06001.ARW')
local O2 = F.photo('/Volumes/Passport/Pictures/2026/2026-10-03/DSC06101.ARW')
local Other = F.photo('/Volumes/Passport/Pictures/2025/2025-10-02/DSC06001.ARW')   -- same file name, another shoot
F.catalog.folders = { F.folder('Pictures', {
    F.folder('2025', { F.folder('2025-10-02', {}, { Other }) }),
    F.folder('2026', { F.folder('2026-10-01', {}, { A, B }), F.folder('2026-10-02', {}, { O1 }), F.folder('2026-10-03', {}, { O2 }) }) }) }
F.catalog.photos = { A, B, O1, O2, Other }
local waiting = io.open(inbox .. '/cull-decisions.tsv', 'wb')
waiting:write('#cull-decisions v1\n2026-10-02\tDSC06001.ARW\treject\t\t\n2026-10-03\tDSC06101.ARW\tpick\t3\t\n'); waiting:close()
local ai = io.open(inbox .. '/pending.tsv', 'wb')
ai:write('2026-10-02\tDSC06001.ARW\tRed\tTEST-AI\tTEST AI: launch.\n'); ai:close()
local nConfirms = #F.dialog.confirms
F.dialog.answers = { 'cancel' }
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch: asked once', #F.dialog.confirms, nConfirms + 1)
eq('launch: names the culls', F.dialog.confirms[#F.dialog.confirms], 'Culling Bay has 2 phone culls and AI captions and keywords for 1 photo waiting. Apply now?')
eq('launch: Not now applies nothing', O1.pickStatus .. ' ' .. O2.pickStatus, '0 0')
eq('launch: Not now leaves the file waiting', exists(inbox .. '/cull-decisions.tsv'), true)
F.dialog.answers = { 'ok' }
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch: Apply rejects O1', O1.pickStatus, -1)
eq('launch: Apply picks O2 with stars', O2.pickStatus .. ' ' .. tostring(O2.rating), '1 3')
eq('launch: same file name in another shoot untouched', Other.pickStatus, 0)
eq('launch: unrelated photo untouched', A.pickStatus, 1)
eq('launch: input moved to applied/', exists(inbox .. '/cull-decisions.tsv'), false)
eq('launch: the AI file archived', exists(inbox .. '/pending.tsv'), false)
eq('launch: AI caption applied', O1.caption, 'TEST AI: launch.')
local readback = assert(io.open(inbox .. '/applied/20261010-120004-catalog.tsv', 'rb'))
eq('launch: unrelated shoot included in full catalog read-back',
    readback:read('*a'):find('2025-10-02\tDSC06001.ARW\t0\t0', 1, true) ~= nil, true)
readback:close()
local nMsgs = #F.dialog.messages
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch: nothing waiting, nothing asked', #F.dialog.confirms, nConfirms + 2)
eq('launch: and nothing said', #F.dialog.messages, nMsgs)

-- people.tsv ----------------------------------------------------------------------------------------
F.catalog.folders = nil
local function put(name, text)
    local out = io.open(inbox .. '/' .. name, 'wb'); out:write(text); out:close()
end
local function putPeople(rows)
    put('people.tsv', '#people v1\n' .. table.concat(rows, '\n') .. '\n')
end
local function lastMessage() return F.dialog.messages[#F.dialog.messages] end
local function receiptText(stampN)
    local f = assert(io.open(inbox .. '/applied/' .. string.format('20261010-12%04d', stampN) .. '-receipt.tsv'))
    local text = f:read('*a'); f:close()
    return text
end
local function names(photo)    -- the keywords a photo holds, sorted, as one string
    local t = {}
    for k in pairs(photo.keywords) do t[#t + 1] = k end
    table.sort(t)
    return table.concat(t, '; ')
end

for id, field in pairs(F.declaredFields) do
    eq('hidden field ' .. id .. ' declares no dataType (Lightroom rejects the schema)', field.dataType, nil)
    eq('hidden field ' .. id .. ' has no title (it stays hidden)', field.title, nil)
end
eq('peopleSet is declared', F.declaredFields.peopleSet ~= nil, true)

-- the very first people sync: the plugin creates People (not exported) and the name under it (exported)
local PD = '/Volumes/Passport/Pictures/2026/2026-10-04/'
local P0 = F.photo(PD .. 'IMG_0000.ARW')
F.catalog.photos = { P0 }
putPeople({ '2026-10-04\tIMG_0000.ARW\tZoe' })
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('people first: Zoe', names(P0), 'People > Zoe')
eq('people first: the parent is not exported', F.catalog.keywords['People'].includeOnExport, false)
eq('people first: a name is exported', F.catalog.keywords['People > Zoe'].includeOnExport, true)
eq('people first: a name sits under the parent', F.catalog.keywords['People > Zoe']:getParent(), F.catalog.keywords['People'])
eq('people first: the parent is top level', F.catalog.keywords['People']:getParent(), nil)

-- keywords you have already, made by hand: created by the fake as plain exported keywords
local P1  = F.photo(PD .. 'IMG_0001.ARW')
local P1v = F.photo(PD .. 'IMG_0001.ARW', { virtual = true })
local P2  = F.photo(PD .. 'IMG_0002.ARW', { keywords = { 'Family', 'People > Pat' } })       -- yours, by hand
local P3  = F.photo(PD .. 'IMG_0003.ARW')
local P5  = F.photo(PD .. 'IMG_0005.ARW', { keywords = { 'People > Pat' } })                 -- not in the file
local P6  = F.photo(PD .. 'IMG_0006.ARW', { keywords = { 'Alex' } })                         -- an Alex elsewhere
local P7  = F.photo(PD .. 'IMG_0007.ARW', { keywords = { 'Family > People > Alex' } })       -- under another People
local P8  = F.photo(PD .. 'IMG_0008.ARW', { keywords = { 'People > Pat' } })                 -- an empty row, never set by us
local P9  = F.photo(PD .. 'IMG_0009.ARW', { keywords = { 'People > Alex' } })                -- you already added Alex
F.catalog.photos = { P1, P1v, P2, P3, P5, P6, P7, P8, P9 }

-- First sync of this People batch.
putPeople({
    '2026-10-04\tIMG_0001.ARW\tAlex|Sam', '2026-10-04\tIMG_0002.ARW\tAlex', '2026-10-04\tIMG_0003.ARW\tSam',
    '2026-10-04\tIMG_0006.ARW\tAlex', '2026-10-04\tIMG_0007.ARW\tAlex', '2026-10-04\tIMG_0008.ARW\t',
    '2026-10-04\tIMG_0009.ARW\tAlex', '2026-10-04\tNOTREAL.ARW\tAlex' })
local writes0, reads0 = F.writes, F.keywordReads
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('people: Alex and Sam on P1', names(P1), 'People > Alex; People > Sam')
eq('people: P1 remembers the pair', P1.props.peopleSet, 'Alex|Sam')
eq('people: a virtual copy gets them too', names(P1v), 'People > Alex; People > Sam')
eq('people: your own keywords stay on P2', names(P2), 'Family; People > Alex; People > Pat')
eq('people: P2 remembers only Alex', P2.props.peopleSet, 'Alex')
eq('people: P3', names(P3), 'People > Sam')
eq('people: an Alex elsewhere is not People > Alex', names(P6), 'Alex; People > Alex')
eq('people: People under another parent is not People', names(P7), 'Family > People > Alex; People > Alex')
eq('people: a photo with no row is untouched', names(P5), 'People > Pat')
eq('people: an empty row that was never ours does nothing', names(P8), 'People > Pat')
eq('people: nothing remembered for it', P8.props.peopleSet, nil)
eq('people: a keyword you had added is taken as ours from here', P9.props.peopleSet, 'Alex')
eq('people: ... and not added twice', names(P9), 'People > Alex')
eq('people: a name is exported', F.catalog.keywords['People > Alex'].includeOnExport, true)
eq('people: the file stays in the inbox', exists(inbox .. '/people.tsv'), true)
eq('people: and is not filed under applied/', exists(inbox .. string.format('/applied/20261010-12%04d-people.tsv', F.stampN)), false)
eq('people: summary counts rows, photos, keywords',
    lastMessage():find('People: 8 row(s); 7 photo(s) changed, 8 keyword(s) added and 0 removed.', 1, true) ~= nil, true)
eq('people: the receipt counts them (as a comment line the server skips)',
    receiptText(F.stampN):find('#cull-receipt v1\n#people photos=7 added=8 removed=0', 1, true) == 1, true)
eq('people: keywords read only for photos with names or something of ours', F.keywordReads - reads0, 7)

-- run 6: the same file again changes nothing at all
writes0, reads0 = F.writes, F.keywordReads
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('people again: no catalog change', F.writes - writes0, 0)
eq('people again: no per-photo keyword reads', F.keywordReads - reads0, 0)
eq('people again: counted as nothing', lastMessage(), 'AI Cull Sync: Nothing is waiting from Culling Bay.')

-- run 7: Culling Bay took Sam off P1 and Alex off P2 and P9, and added Alex to P3. You added Zed to P1
-- and Pat to P3 yourself.
local function addByHand(photo, full)
    local kw = F.photo('x', { keywords = { full } }).kwObjs[full]
    photo.keywords[full], photo.kwObjs[full] = true, kw
end
addByHand(P1, 'People > Zed'); addByHand(P3, 'People > Pat')
putPeople({
    '2026-10-04\tIMG_0001.ARW\tAlex', '2026-10-04\tIMG_0002.ARW\t', '2026-10-04\tIMG_0003.ARW\tAlex|Sam',
    '2026-10-04\tIMG_0006.ARW\tAlex', '2026-10-04\tIMG_0007.ARW\tAlex', '2026-10-04\tIMG_0008.ARW\t',
    '2026-10-04\tIMG_0009.ARW\t' })
writes0, reads0 = F.writes, F.keywordReads
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('people 2: Sam off P1, your Zed stays', names(P1), 'People > Alex; People > Zed')
eq('people 2: P1 remembers Alex only', P1.props.peopleSet, 'Alex')
eq('people 2: and the virtual copy follows', names(P1v), 'People > Alex')
eq('people 2: Alex off P2, your Family and Pat stay', names(P2), 'Family; People > Pat')
eq('people 2: P2 remembers nobody', P2.props.peopleSet, nil)
eq('people 2: Alex added to P3, your Pat stays', names(P3), 'People > Alex; People > Pat; People > Sam')
eq('people 2: P3 remembers both', P3.props.peopleSet, 'Alex|Sam')
eq('people 2: the Alex you had added is ours once Culling Bay has said so, and goes', names(P9), '')
eq('people 2: P5, P6, P7, P8 as they were', names(P5) .. '|' .. names(P6) .. '|' .. names(P7) .. '|' .. names(P8),
    'People > Pat|Alex; People > Alex|Family > People > Alex; People > Alex|People > Pat')
eq('people 2: summary',
    lastMessage():find('People: 7 row(s); 5 photo(s) changed, 1 keyword(s) added and 4 removed.', 1, true) ~= nil, true)
eq('people 2: the empty rows read nothing but P9 (which was ours)', F.keywordReads - reads0, 7)

-- An approved sync also restores a wanted keyword taken off by hand.
P3.keywords['People > Alex'], P3.kwObjs['People > Alex'] = nil, nil
put('pending.tsv', '2026-10-04\tIMG_0005.ARW\t\tTEST-AI\tCaption.\n')
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('people 3: the wanted keyword is put back', names(P3), 'People > Alex; People > Pat; People > Sam')
eq('people 3: nothing else changed', lastMessage():find('1 photo(s) changed, 1 keyword(s) added and 0 removed.', 1, true) ~= nil, true)

-- the launch offer for people: the shoots are found without a selection, and only photos whose names
-- differ from what we set are counted; people.tsv stays, so it must not be offered twice
local Q1 = F.photo('/Volumes/Passport/Pictures/2026/2026-10-05/IMG_1001.ARW')
local Q2 = F.photo('/Volumes/Passport/Pictures/2026/2026-10-05/IMG_1002.ARW')
local Q3 = F.photo('/Volumes/Passport/Pictures/2026/2026-10-06/IMG_1003.ARW')
F.catalog.folders = { F.folder('Pictures', { F.folder('2026', {
    F.folder('2026-10-05', {}, { Q1, Q2 }), F.folder('2026-10-06', {}, { Q3 }) }) }) }
F.catalog.photos = { P1, Q1, Q2, Q3 }
putPeople({ '2026-10-05\tIMG_1001.ARW\tAlex', '2026-10-05\tIMG_1002.ARW\tSam', '2026-10-06\tIMG_1003.ARW\t',
            '2026-11-01\tNOTHERE.ARW\tAlex' })       -- the last shoot is not in this catalog
nConfirms, nMsgs = #F.dialog.confirms, #F.dialog.messages
F.dialog.answers = { 'cancel' }
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch people: asked once', #F.dialog.confirms, nConfirms + 1)
eq('launch people: counts the two photos that would change',
    F.dialog.confirms[#F.dialog.confirms], 'Culling Bay has names for 2 photos waiting. Apply now?')
eq('launch people: Not now applies nothing', names(Q1) .. names(Q2), '')
eq('launch people: Not now leaves the file', exists(inbox .. '/people.tsv'), true)
F.dialog.answers = { 'ok' }
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch people: Apply adds Alex', names(Q1), 'People > Alex')
eq('launch people: Apply adds Sam', names(Q2), 'People > Sam')
eq('launch people: an empty row never set by us does nothing', names(Q3), '')
eq('launch people: the file stays in the inbox', exists(inbox .. '/people.tsv'), true)
eq('launch people: the unrelated photo is untouched', names(P1), 'People > Alex; People > Zed')
nConfirms = #F.dialog.confirms
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch people: nothing differs now, so nothing is asked', #F.dialog.confirms, nConfirms)

-- a phone cull and a people change at once: one question, one pass
putPeople({ '2026-10-05\tIMG_1001.ARW\tAlex|Sam', '2026-10-05\tIMG_1002.ARW\tSam', '2026-10-06\tIMG_1003.ARW\t' })
put('cull-decisions.tsv', '#cull-decisions v1\n2026-10-06\tIMG_1003.ARW\treject\t\t\n')
F.dialog.answers = { 'ok' }
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
local title = F.dialog.confirms[#F.dialog.confirms]
eq('launch both: the offer counts each kind', title,
    'Culling Bay has 1 phone cull and names for 1 photo waiting. Apply now?')
eq('launch both: Q3 rejected', Q3.pickStatus, -1)
eq('launch both: Q1 gets Sam too', names(Q1), 'People > Alex; People > Sam')
eq('launch both: the phone file is filed under applied/', exists(inbox .. '/cull-decisions.tsv'), false)
eq('launch both: the people file is not', exists(inbox .. '/people.tsv'), true)
eq('launch both: the summary has both',
    lastMessage():find('1 flag(s) set', 1, true) ~= nil and lastMessage():find('1 photo(s) changed, 1 keyword(s) added', 1, true) ~= nil, true)

-- only shoots this catalog doesn't have: silent
putPeople({ '2026-11-01\tNOTHERE.ARW\tAlex' })
nConfirms = #F.dialog.confirms
dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
eq('launch people: shoots not in the catalog are not offered', #F.dialog.confirms, nConfirms)

-- the menu sync takes the phone file along with people.tsv and files only that one
putPeople({ '2026-10-05\tIMG_1002.ARW\tSam|Alex' })
put('cull-decisions.tsv', '#cull-decisions v1\n2026-10-05\tIMG_1002.ARW\tpick\t3\t\n')
F.catalog.photos = { Q1, Q2, Q3 }
dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
eq('menu: matches the people row', names(Q2), 'People > Alex; People > Sam')
eq('menu: the phone file came along', Q2.pickStatus .. ' ' .. tostring(Q2.rating), '1 3')
eq('menu: the phone file was filed', exists(inbox .. '/cull-decisions.tsv'), false)
eq('menu: people.tsv was not', exists(inbox .. '/people.tsv'), true)
eq('menu: one receipt holds both',
    receiptText(F.stampN):find('#people photos=1 added=1 removed=0\n', 1, true) ~= nil
        and receiptText(F.stampN):find('IMG_1002.ARW\tapplied\tpick', 1, true) ~= nil, true)

local function runMenu()
    dofile('lightroom-plugin/AICull.lrplugin/SyncAICull.lua')
end
local function runLaunch()
    dofile('lightroom-plugin/AICull.lrplugin/Startup.lua')
end
local function contents(name)
    local f = assert(io.open(inbox .. '/' .. name, 'rb'))
    local data = f:read('*a')
    f:close()
    return data
end

-- A first run with all three inputs and a later import.
os.remove(inbox .. '/people.tsv')
F.catalog.folders = nil
local L = F.photo('/photos/here/HERE.ARW')
local Twin = F.photo('/photos/here/TwIn.ARW')
local Later = F.photo('/photos/later/LATER.ARW')
local MuchLater = F.photo('/photos/later/MUCHLATER.ARW')
F.catalog.photos = { L, Twin }
local current = 'here\tHERE.ARW\t\tAI\tHere.\n'
local future = 'later\tLATER.ARW\t\tAI\tLatest.\n'
local older = 'later\tLATER.ARW\t\tOLD\tOlder.\n'
local muchLater = 'later\tMUCHLATER.ARW\t\tAI\tMuch later.\n'
local phone = Core.DECISIONS_HEADER .. '\nhere\tHERE.ARW\tpick\t4\t\n'
local people = Core.PEOPLE_HEADER .. '\nhere\tTWIN.JPG\tAlex\n'
put(Core.AI_FILE, current .. future)
put(Core.WAITING_FILE, older .. muchLater)
put(Core.DECISIONS_FILE, phone)
put(Core.PEOPLE_FILE, people)
nConfirms, writes0 = #F.dialog.confirms, F.writes
local stamp0 = F.stampN
F.dialog.answers = { 'cancel' }
runLaunch()
eq('all inputs offered in a single launch question', #F.dialog.confirms - nConfirms, 1)
eq('all inputs counted', F.dialog.confirms[#F.dialog.confirms],
    'Culling Bay has 1 phone cull, AI captions and keywords for 1 photo, and names for 1 photo waiting. Apply now?')
eq('Not now makes no writes', F.writes, writes0)
eq('Not now writes no receipt or read-back', F.stampN, stamp0)
eq('Not now leaves pending intact', contents(Core.AI_FILE), current .. future)
eq('Not now leaves waiting intact', contents(Core.WAITING_FILE), older .. muchLater)
eq('Not now leaves decisions intact', contents(Core.DECISIONS_FILE), phone)
eq('Not now leaves People intact', contents(Core.PEOPLE_FILE), people)
runMenu()
eq('menu and launch use the same question', F.dialog.confirms[#F.dialog.confirms], F.dialog.confirms[nConfirms + 1])
eq('Apply needs one confirmation', #F.dialog.confirms - nConfirms, 2)
eq('Apply writes AI caption', L.caption, 'Here.')
eq('Apply writes phone flag and rating', L.pickStatus .. '/' .. L.rating, '1/4')
eq('Apply writes People names on a unique twin', names(Twin), 'People > Alex')
eq('twin tracks names on the catalog photo', Twin.props.peopleSet, 'Alex')
eq('unmatched rows go to waiting and pending wins on a duplicate',
    contents(Core.WAITING_FILE), future .. muchLater)
eq('pending is archived as a complete snapshot',
    contents(string.format('applied/20261010-12%04d-pending.tsv', F.stampN)), current .. future)
eq('pending is no longer in the inbox', exists(inbox .. '/' .. Core.AI_FILE), false)
eq('waiting is written with a rename', F.commands[#F.commands]:find("'/bin/mv' '-f'", 1, true) == 1, true)

nConfirms, nMsgs = #F.dialog.confirms, #F.dialog.messages
runLaunch()
eq('unimported AI rows and unchanged People produce no launch question', #F.dialog.confirms, nConfirms)
eq('unimported AI rows and unchanged People produce no launch message', #F.dialog.messages, nMsgs)
runMenu()
eq('menu reports nothing waiting for this catalog', lastMessage(), 'AI Cull Sync: Nothing is waiting from Culling Bay.')
F.catalog.photos = { L, Twin, Later }
runLaunch()
eq('later import has one waiting AI photo', F.dialog.confirms[#F.dialog.confirms],
    'Culling Bay has AI captions and keywords for 1 photo waiting. Apply now?')
eq('waiting row applied after import', Later.caption, 'Latest.')
eq('only the remaining unmatched row is kept', contents(Core.WAITING_FILE), muchLater)
F.catalog.photos = { L, Twin, Later, MuchLater }
runMenu()
eq('last waiting row applied', MuchLater.caption, 'Much later.')
eq('waiting file is empty after its last row lands', contents(Core.WAITING_FILE), '')

putPeople({ 'here\tTWIN.JPG\t' })
runMenu()
eq('empty People row takes names off the twin', names(Twin), '')
eq('empty People row clears peopleSet on the twin', Twin.props.peopleSet, nil)
putPeople({ 'here\tTWIN.JPG\tAlex', 'here\tTwIn.ARW\tSam' })
runMenu()
eq('exact row takes precedence over the twin', names(Twin), 'People > Sam')

-- Refuse a whole file when its header or AI rows are wrong, including the DAN-202 read-back.
local catalogFile = Core.CATALOG_HEADER .. '\nhere\tHERE.ARW\t1\t0\tyou\t\n'
put(Core.DECISIONS_FILE, 'here\tHERE.ARW\treject\t\t\n')
put(Core.AI_FILE, catalogFile)
put(Core.WAITING_FILE, Core.PEOPLE_HEADER .. '\nhere\tHERE.ARW\tAlex\n')
put(Core.PEOPLE_FILE, phone)
nConfirms, nMsgs, writes0 = #F.dialog.confirms, #F.dialog.messages, F.writes
runLaunch()
eq('only wrong files stays silent at launch', #F.dialog.confirms .. '/' .. #F.dialog.messages, nConfirms .. '/' .. nMsgs)
runMenu()
eq('menu reports all wrong filenames', lastMessage(), 'AI Cull Sync: Nothing is waiting from Culling Bay.\n\n'
    .. 'Skipped inbox files: cull-decisions.tsv, pending.tsv, pending-waiting.tsv, people.tsv.')
eq('wrong files never write catalog changes', F.writes, writes0)
eq('wrong read-back stays in the inbox', contents(Core.AI_FILE), catalogFile)
eq('wrong phone file did not reject the photo', L.pickStatus, 1)

local malformed = 'here\tHERE.ARW\t\tJunk keyword\tA bad caption.\nwrong row\n'
put(Core.AI_FILE, malformed)
put(Core.PEOPLE_FILE, Core.PEOPLE_HEADER .. '\nhere\tHERE.ARW\tAlex\n')
runMenu()
eq('bad files are named in the offer for valid work', F.dialog.details[#F.dialog.details].text,
    'Skipped inbox files: cull-decisions.tsv, pending.tsv, pending-waiting.tsv.')
eq('valid people file still applies', names(L), 'AI; People > Alex')
eq('a malformed AI file is refused in full', L.keywords['Junk keyword'], nil)
eq('malformed AI file stays intact', contents(Core.AI_FILE), malformed)
os.remove(inbox .. '/' .. Core.DECISIONS_FILE)
local waitingRejected = contents(Core.WAITING_FILE)
local noPhoto = 'not-imported\tIMG.ARW\t\tAI\tKeep me.\n'
local batch = current .. noPhoto
put(Core.AI_FILE, batch)
runMenu()
eq('a wrong waiting file is never overwritten', contents(Core.WAITING_FILE), waitingRejected)
eq('pending stays if unmatched rows cannot be saved', contents(Core.AI_FILE), batch)

-- A rename failure leaves both inputs intact. A changed PC batch is kept for a fresh read.
put(Core.WAITING_FILE, '')
F.failRename = true
runMenu()
eq('failed waiting rename preserves the existing waiting file', contents(Core.WAITING_FILE), '')
eq('failed waiting rename preserves pending', contents(Core.AI_FILE), batch)
F.failRename = false
F.dialog.onConfirm = function()
    put(Core.AI_FILE, batch .. 'new-shoot\tNEW.ARW\t\tAI\tJust exported.\n')
end
runMenu()
F.dialog.onConfirm = nil
eq('PC update during confirmation stays queued', contents(Core.AI_FILE),
    batch .. 'new-shoot\tNEW.ARW\t\tAI\tJust exported.\n')
eq('changed pending input is reported', lastMessage():find('The inbox file changed during sync.', 1, true) ~= nil, true)
os.remove(inbox .. '/' .. Core.AI_FILE)
os.remove(inbox .. '/' .. Core.WAITING_FILE)

-- The 1 Dec case: 2.3 marked the junk [yours]; the PC flags those rows yours-1dec.
do
    local junk = F.photo('/photos/dec1/JUNK.ARW', { caption = 'you' })
    local mine = F.photo('/photos/dec1/MINE.ARW', { caption = 'Thank you' })
    local unflagged = F.photo('/photos/dec1/UNFLAGGED.ARW', { caption = 'phone' })
    junk.props.aiCaption, mine.props.aiCaption, unflagged.props.aiCaption = Core.YOURS, Core.YOURS, Core.YOURS
    F.catalog.photos = { junk, mine, unflagged }
    put(Core.REPAIR_FILE, Core.REPAIR_HEADER .. '\ndec1\tJUNK.ARW\tA cat on a sofa.\tyours-1dec\n'
        .. 'dec1\tMINE.ARW\tShould not land.\tyours-1dec\ndec1\tUNFLAGGED.ARW\tShould not land either.\n')
    F.dialog.answers = { 'ok' }
    runMenu()
    eq('1 Dec: the offer counts only flagged junk', F.dialog.confirms[#F.dialog.confirms],
        'Culling Bay has repairs for 1 caption from the 29 Nov sync waiting. Apply now?')
    eq('1 Dec: flagged junk is restored', junk.caption, 'A cat on a sofa.')
    eq('1 Dec: ... and tracked as the AI sentence', junk.props.aiCaption, 'A cat on a sofa.')
    eq('1 Dec: text Danny wrote is untouched', mine.caption, 'Thank you')
    eq('1 Dec: ... and stays his', mine.props.aiCaption, Core.YOURS)
    eq('1 Dec: an unflagged [yours] caption is untouched', unflagged.caption, 'phone')
    eq('1 Dec: repair file archived', exists(inbox .. '/' .. Core.REPAIR_FILE), false)
end

-- A repair-only file is offered before any caption writes.
do
    local fixed = F.photo('/photos/repair/FIXED.ARW', { caption = NOTE .. '\nMy words.  phone' })
    local edited = F.photo('/photos/repair/EDITED.ARW', { caption = 'you' })
    local unanswered = F.photo('/photos/repair/UNANSWERED.ARW', { caption = NOTE .. '\r\nyou' })
    local owned = F.photo('/photos/repair/OWNED.ARW', { caption = 'you' })
    fixed.props.aiCaption, edited.props.aiCaption, unanswered.props.aiCaption = 'phone\t', 'you\t', 'you\t'
    F.catalog.photos = { fixed, edited, unanswered, owned }
    local repairs = Core.REPAIR_HEADER .. '\nrepair\tFIXED.ARW\tRestored.\nrepair\tEDITED.ARW\tFrom AI.\n'
        .. 'repair\tOWNED.ARW\tIgnore me.\n'
    put(Core.REPAIR_FILE, repairs)
    local before = F.writes
    F.dialog.answers = { 'cancel' }
    runLaunch()
    eq('repair-only launch offer', F.dialog.confirms[#F.dialog.confirms],
        'Culling Bay has repairs for 2 captions from the 29 Nov sync waiting. Apply now?')
    eq('repair Not now writes nothing', F.writes, before)
    eq('repair Not now keeps the input', contents(Core.REPAIR_FILE), repairs)
    F.dialog.onConfirm = function() edited.caption = 'My rewrite while the offer was open.' end
    runMenu()
    F.dialog.onConfirm = nil
    eq('repair keeps burst note and own text', fixed.caption, NOTE .. '\nMy words.  Restored.')
    eq('repair tracks the restored sentence', fixed.props.aiCaption, 'Restored.')
    eq('repair respects an edited caption', edited.caption, 'My rewrite while the offer was open.')
    eq('repair clears the edited caption field', edited.props.aiCaption, nil)
    eq('repair leaves a photo with no sentence alone', unanswered.caption, NOTE .. '\r\nyou')
    eq('repair keeps junk field for a photo with no sentence', unanswered.props.aiCaption, 'you\t')
    eq('repair requires a junk field even if caption looks like junk', owned.caption, 'you')
    eq('repair-only applies no keywords', names(fixed), '')
    eq('repair reports both outcomes and the missing sentence', lastMessage():find(
        '29 Nov captions: 1 repaired, 1 left as yours, 1 without an AI sentence.', 1, true) ~= nil, true)
    local report = receiptText(F.stampN)
    eq('repair receipt records a restored caption', report:find(
        'repair\tFIXED.ARW\tcaption_repaired\trestored AI sentence', 1, true) ~= nil, true)
    eq('repair receipt records a caption left as yours', report:find(
        'repair\tEDITED.ARW\tcaption_repair_left\tcaption no longer matches the junk text', 1, true) ~= nil, true)
    eq('repair input archived in full', contents(string.format('applied/20261010-12%04d-caption-repair.tsv', F.stampN)), repairs)
    eq('repair input removed after Apply', exists(inbox .. '/' .. Core.REPAIR_FILE), false)

    put(Core.REPAIR_FILE, Core.CATALOG_HEADER .. '\nrepair\tUNANSWERED.ARW\tWrong.\n')
    runMenu()
    eq('wrong repair header refused', lastMessage():find('Skipped inbox files: caption-repair.tsv.', 1, true) ~= nil, true)
    put(Core.REPAIR_FILE, Core.REPAIR_HEADER .. '\nrepair\tUNANSWERED.ARW\tValid.\nrepair\tFIXED.ARW\tBad\trow\n')
    runMenu()
    eq('malformed repair file refused', lastMessage():find('Skipped inbox files: caption-repair.tsv.', 1, true) ~= nil, true)
    eq('refused repair never changes a valid row from that file', unanswered.caption, NOTE .. '\r\nyou')

    put(Core.AI_FILE, 'repair\tUNANSWERED.ARW\t\tAI\t \n')
    runMenu()
    eq('a blank AI sentence keeps the caption exactly as it was', unanswered.caption, NOTE .. '\r\nyou')
    eq('a blank AI sentence keeps the junk field available for repair', unanswered.props.aiCaption, 'you\t')

    put(Core.REPAIR_FILE, Core.REPAIR_HEADER .. '\nrepair\tUNANSWERED.ARW\tOlder sentence.\n')
    put(Core.AI_FILE, 'repair\tUNANSWERED.ARW\t\tAI\tLatest sentence.\n')
    local onlyPending = F.photo('/photos/repair/ONLY.ARW', { caption = 'phone' })
    onlyPending.props.aiCaption = 'phone\t'
    F.catalog.photos[#F.catalog.photos + 1] = onlyPending
    put(Core.WAITING_FILE, 'repair\tONLY.ARW\t\tAI\tWaiting sentence.\n')
    runMenu()
    eq('AI and repair show in one question', F.dialog.confirms[#F.dialog.confirms],
        'Culling Bay has AI captions and keywords for 2 photos and repairs for 2 captions from the 29 Nov sync waiting. Apply now?')
    eq('pending AI sentence takes precedence', unanswered.caption, NOTE .. '\r\nLatest sentence.')
    eq('waiting AI row also repairs', onlyPending.caption, 'Waiting sentence.')
    eq('normal AI keywords still apply alongside repair', names(unanswered), 'AI')
    eq('normal AI path uses the repair outcome', receiptText(F.stampN):find(
        'repair\tUNANSWERED.ARW\tcaption_repaired\t', 1, true) ~= nil, true)
    os.remove(inbox .. '/' .. Core.WAITING_FILE)
    F.catalog.photos = { L, Twin, Later, MuchLater }
end

-- Passport learns a clean URL, then mounts it only after a successful port check.
F.drive.mounts = '//danny:p%40ssword@SomeHost._smb._tcp.local/Passport on /Volumes/Passport (smbfs, nodev)\n'
local url = 'smb://SomeHost._smb._tcp.local/Passport'
nConfirms, nMsgs = #F.dialog.confirms, #F.dialog.messages
runLaunch()
eq('empty inbox is quiet at launch', #F.dialog.confirms .. '/' .. #F.dialog.messages, nConfirms .. '/' .. nMsgs)
eq('already connected learns the sanitized URL', F.prefs.passportURL, url)
eq('only the sanitized URL was stored', #F.prefWrites, 1)
eq('credentials were never written', F.prefWrites[1].value, url)
local mountCommand = F.commands[#F.commands]
eq('mount table temp file is private', mountCommand:match('^umask 077;') ~= nil, true)
eq('mount table temp file is deleted', exists(assert(mountCommand:match(" > '([^']+)'$"))), false)
runMenu()
eq('empty menu check has a message', lastMessage(), 'AI Cull Sync: Nothing is waiting from Culling Bay.')

local disconnected = "AI Cull Sync: Passport isn't connected. Connect it once in Finder "
    .. '(Go > Connect to Server) and the plug-in will remember it.'
F.drive.mounted = false
F.prefs.passportURL = nil
local commandCount = #F.commands
nConfirms, nMsgs = #F.dialog.confirms, #F.dialog.messages
runLaunch()
eq('disconnected launch without address is silent', #F.dialog.confirms .. '/' .. #F.dialog.messages,
    nConfirms .. '/' .. nMsgs)
runMenu()
eq('no saved address runs no commands', #F.commands, commandCount)
eq('no saved address tells the user how to connect', lastMessage(), disconnected)

F.prefs.passportURL = url
runMenu()
eq('unreachable host only gets the port check', #F.commands - commandCount, 1)
eq('port check uses a short timeout and the Bonjour service\'s .local name',
    F.commands[#F.commands]:find("'/usr/bin/nc' '-z' '-G' '2' 'SomeHost.local' '445'", 1, true) == 1, true)
eq('unreachable host is reported by hand', lastMessage(), disconnected)

F.drive.reachable = true
commandCount = #F.commands
runMenu()
eq('reachable host allows the mount command', #F.commands - commandCount, 2)
eq('mount command uses the sanitized URL',
    F.commands[#F.commands]:find([['mount volume "smb://SomeHost._smb._tcp.local/Passport"']], 1, true) ~= nil, true)
eq('failed mount is reported by hand', lastMessage(), disconnected)

F.drive.mountStatus = 0
local sleepCount = #F.sleeps
runMenu()
eq('successful mount with no inbox stops waiting after ten seconds', #F.sleeps - sleepCount, 20)
eq('missing inbox after mount is reported by hand', lastMessage(), disconnected)
F.drive.mountDelay = 1
F.drive.mountRequested = false
put(Core.AI_FILE, 'here\tHERE.ARW\t\tAI\tMounted.\n')
sleepCount = #F.sleeps
nConfirms = #F.dialog.confirms
runMenu()
eq('successful mount waits for the inbox', #F.sleeps - sleepCount, 2)
eq('mount then asks about waiting data', #F.dialog.confirms - nConfirms, 1)
eq('the mounted inbox syncs normally', L.caption, 'Mounted.')
for _, write in ipairs(F.prefWrites) do
    eq('saved Passport preferences contain no credentials', write.value, url)
end

-- Lightroom Auto shares the launch and menu offer.
local function autoRequest(digit, body)
    local dir = 'lr-auto/' .. string.rep(digit, 32)
    os.execute('mkdir -p "' .. inbox .. '/' .. dir .. '"')
    put(dir .. '/request.tsv', body)
    return dir
end
local autoHeader = '#lr-auto-request v1\n#size=3000\n#remove_location=1\n'
local autoPhoto = F.photo('/photos/auto/IMG_01.ARW', { develop = { exposure = 1.5 } })
local broken = F.photo('/photos/auto/IMG_02.ARW', { develop = { exposure = -0.5 } })
local extra = F.photo('/photos/auto/IMG_03.ARW')
local otherCopy = F.photo(autoPhoto.path, { virtual = true, develop = { exposure = 2 } })
broken.failExport = true
F.catalog.photos = { otherCopy, autoPhoto, broken, extra }
F.catalog.selection = { extra, autoPhoto }
F.catalog.sources = { F.folder('Earlier selection') }
F.catalog.filter = { searchStringActive = true }
F.module = 'library'
local requestText = autoHeader .. 'auto\tIMG_01.ARW\nauto\tNOT_HERE.ARW\nauto\tIMG_02.ARW\nauto\tIMG_03.ARW\n'
local autoDir = autoRequest('a', requestText)
local badDir = autoRequest('b', requestText:gsub('request v1', 'request v2'))
put(Core.AI_FILE, 'auto\tIMG_03.ARW\t\tAI\tAuto offer.\n')
local autoCount, startWrites = #F.dialog.confirms, F.writes
F.dialog.answers = { 'cancel' }
runLaunch()
eq('Auto launch uses one question', #F.dialog.confirms, autoCount + 1)
eq('Auto launch counts all rows alongside metadata', F.dialog.confirms[#F.dialog.confirms],
    'Culling Bay has AI captions and keywords for 1 photo and Lightroom Auto JPEGs for 4 photos waiting. Apply now?')
eq('Auto warns about the bad header', F.dialog.details[#F.dialog.details].text,
    'Skipped inbox files: ' .. badDir .. '/request.tsv.')
eq('Auto Not now leaves the catalog alone', F.writes, startWrites)
eq('Auto Not now renders no JPEGs', #F.exports, 0)
eq('Auto Not now writes no result', exists(inbox .. '/' .. autoDir .. '/done.tsv'), false)
eq('Auto Not now leaves the request alone', contents(autoDir .. '/request.tsv'), requestText)

runMenu()
eq('Auto menu uses the same question', #F.dialog.confirms, autoCount + 2)
eq('Auto matches the master even when a virtual copy is first', #autoPhoto.copies, 1)
local collection = F.catalog.collections['Culling Bay · Lightroom Auto']
eq('Auto collection contains the first copy', collection and collection.photos[autoPhoto.copies[1]], true)
eq('Auto collection contains the copy that failed export', collection and collection.photos[broken.copies[1]], true)
eq('Auto continues after an export failure', collection and collection.photos[extra.copies[1]], true)
eq('Auto collection does not contain the master', collection and collection.photos[autoPhoto], nil)
eq('Auto keeps the master develop settings', autoPhoto.develop.exposure, 1.5)
eq('Auto leaves the master Auto flag unset', autoPhoto.develop.auto, nil)
eq('Auto leaves earlier virtual copies alone', otherCopy.develop.auto, nil)
eq('Auto copies inherit develop settings', autoPhoto.copies[1] and autoPhoto.copies[1].develop.exposure, 1.5)
eq('Auto is on for the exported copy', autoPhoto.copies[1] and autoPhoto.copies[1].develop.auto, true)
eq('Auto restores active photo', F.catalog.selection[1], extra)
eq('Auto restores second selected photo', F.catalog.selection[2], autoPhoto)
eq('Auto restores source', F.catalog.sources[1]:getName(), 'Earlier selection')
eq('Auto restores filter', F.catalog.filter.searchStringActive, true)
eq('Auto restores module', F.module, 'library')
eq('Auto JPEG renders the copy', contents(autoDir .. '/01.jpg'), 'fake JPEG from ' .. autoPhoto.path)
eq('Auto writes its results with one row per photo', contents(autoDir .. '/done.tsv'),
    '#lr-auto-done v1\nauto\tIMG_01.ARW\t01.jpg\nauto\tNOT_HERE.ARW\tmissing\n'
    .. 'auto\tIMG_02.ARW\tfailed: fake export failure Try again.\nauto\tIMG_03.ARW\t04.jpg\n')
eq('Auto skips the bad header', exists(inbox .. '/' .. badDir .. '/done.tsv'), false)
local settings = F.exports[1].settings
eq('Auto export format', settings.LR_format, 'JPEG')
eq('Auto export colour space', settings.LR_export_colorSpace, 'sRGB')
eq('Auto export quality', settings.LR_jpeg_quality, 0.9)
eq('Auto sizes to the long edge', settings.LR_size_resizeType, 'longEdge')
eq('Auto constrains large exports', settings.LR_size_doConstrain, true)
eq('Auto large export edge', settings.LR_size_maxHeight, 3000)
eq('Auto honours removal of location', settings.LR_removeLocationMetadata, true)
runMenu()
eq('Auto done and invalid requests do not ask again', #F.dialog.confirms, autoCount + 2)

local retryDir = autoRequest('c', '#lr-auto-request v1\n#size=0\n#remove_location=0\nauto\tIMG_01.ARW\n')
F.failMove = true
runMenu()
eq('Auto leaves request unfinished if it cannot publish done.tsv', exists(inbox .. '/' .. retryDir .. '/done.tsv'), false)
F.failMove = false
runMenu()
eq('Auto reuses the named copy when retrying a request', #autoPhoto.copies, 2)
eq('Auto retry finishes the request', exists(inbox .. '/' .. retryDir .. '/done.tsv'), true)
settings = F.exports[#F.exports].settings
eq('Auto full export does not resize', settings.LR_size_doConstrain, false)
eq('Auto honours keeping location', settings.LR_removeLocationMetadata, false)

local blockedDir = autoRequest('d', autoHeader .. 'auto\tIMG_01.ARW\n')
F.blockSelection = function(photo) return photo == autoPhoto end
local autoCalls = #F.autoCalls
runMenu()
eq('Auto refuses to edit if the photo selection is wrong', #F.autoCalls, autoCalls)
eq('Auto records the selection failure', contents(blockedDir .. '/done.tsv'),
    '#lr-auto-done v1\nauto\tIMG_01.ARW\tfailed: Could not select just the Lightroom Auto photo.\n')
F.blockSelection = nil

local removedDir = autoRequest('f', autoHeader .. 'auto\tIMG_01.ARW\n')
F.dialog.onConfirm = function() os.remove(inbox .. '/' .. removedDir .. '/request.tsv') end
runMenu()
F.dialog.onConfirm = nil
eq('Auto skips a request deleted while the question was open', #F.autoCalls, autoCalls)
eq('Auto does not recreate a deleted request', exists(inbox .. '/' .. removedDir .. '/done.tsv'), false)

F.catalog.photos = {}
local emptyDir = autoRequest('e', autoHeader .. 'auto\tIMG_01.ARW\n')
runMenu()
eq('Auto can finish an all-missing request in an empty catalog', contents(emptyDir .. '/done.tsv'),
    '#lr-auto-done v1\nauto\tIMG_01.ARW\tmissing\n')

for _, message in ipairs(F.dialog.messages) do
    if message:match('^AI Cull Sync error:') then eq('unexpected sync error', message, nil) end
end

os.execute('rm -rf "' .. inbox .. '"')
print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
