-- Run from the repo root with lua5.1 lightroom-plugin/tests/test_merges.lua.
-- Scratch files exercise real moves. The fake SDK enforces catalog write access.
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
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
    local file = assert(io.open(path, 'wb'))
    assert(file:write(data))
    assert(file:close())
end
local function read(path)
    local file = assert(io.open(path, 'rb'))
    local data = file:read('*a')
    file:close()
    return data
end
local function message() return F.dialog.messages[#F.dialog.messages] end
local function contains(text, value) return text:find(value, 1, true) ~= nil end

local root = F.scratchName()
os.remove(root)
Sync.INBOX = root .. '/AICullInbox'
local folder = '2026-10-01'
local shoot = root .. '/Pictures/2026/' .. folder .. '/'
local staging = Sync.INBOX .. '/merges/2026/' .. folder .. '/'
files.createDirectory(shoot)
files.createDirectory(staging)
local decisions = Sync.INBOX .. '/' .. Core.DECISIONS_FILE
local function decide(...)
    write(decisions, Core.DECISIONS_HEADER .. '\n' .. folder .. '\t'
        .. table.concat({...}, '\n' .. folder .. '\t') .. '\n')
end
local function report(kind)
    return read(string.format('%s/applied/20261010-1200%02d-%s.tsv', Sync.INBOX, F.stampN, kind))
end

local hdr = 'A-HDR.dng'
local note = 'Merged into ' .. hdr
local burst = Core.NOTE_PREFIX .. 'A'
local a = F.photo(shoot .. 'A.ARW', { caption = burst .. '\nMy caption.', keywords = { 'Cull > Burst reject' } })
local b = F.photo(shoot .. 'B.ARW')
local manual = F.photo(shoot .. 'C.ARW', { pickStatus = 1, caption = 'Mine.' })
F.catalog.photos = { a, b, manual }
write(staging .. hdr, 'HDR')
decide(hdr .. '\tpick\t4\t', 'A.ARW\treject\t\t' .. note, 'B.ARW\treject\t\t' .. note,
    'C.ARW\treject\t\t' .. note)
write(Sync.INBOX .. '/pending.tsv', folder .. '\t' .. hdr .. '\t\tLandscape\tEvening light.\n')
write(Sync.INBOX .. '/people.tsv', Core.PEOPLE_HEADER .. '\n' .. folder .. '\t' .. hdr .. '\tPat\n')
F.dialog.answers = { 'cancel' }
Sync.checkAndOffer({})
eq('decline leaves staging intact', read(staging .. hdr), 'HDR')
eq('decline leaves catalog intact', #F.catalog.photos, 3)
eq('decline leaves source intact', a.caption, burst .. '\nMy caption.')

Sync.checkAndOffer({})
eq('HDR imported once', #F.catalog.photos, 4)
eq('import summary', contains(message(), 'Merged DNGs imported: 1'), true)
eq('staging cleared', files.exists(staging .. hdr), false)
eq('shoot file', read(shoot .. hdr), 'HDR')
local merged = F.catalog.photos[4]
eq('catalog path', merged.path, shoot .. hdr)
eq('merge picked', merged.pickStatus, 1)
eq('merge rated', merged.rating, 4)
eq('merge caption', merged.caption, 'Evening light.')
eq('AI keyword', merged.keywords.Landscape, true)
eq('People keyword', merged.keywords['People > Pat'], true)
eq('no deferred AI', files.exists(Sync.INBOX .. '/' .. Core.WAITING_FILE), false)
eq('import in receipt', contains(report('receipt'), hdr .. '\tapplied\tpick'), true)
eq('import in readback', contains(report('catalog'), hdr .. '\t1\t4\tphone\tphone'), true)
eq('no duplicate readback', select(2, report('catalog'):gsub('A%-HDR%.dng', '')), 1)
eq('source rejected', a.pickStatus, -1)
eq('burst note replaced', a.caption, note .. '\nMy caption.')
eq('source keyword', a.keywords['Cull > Merged source'], true)
eq('old burst keyword removed', a.keywords['Cull > Burst reject'], nil)
eq('source with no caption', b.caption, note)
eq('manual pick protected', manual.pickStatus, 1)
eq('manual caption protected', manual.caption, 'Mine.')
eq('no source tag on manual pick', manual.keywords['Cull > Merged source'], nil)
eq('merge gets a standard preview', #F.thumbnails == 1 and F.thumbnails[1] == merged, true)
eq('merge gets no Smart Preview', merged.smartPreview, nil)

-- Override, then reverse it. A second staged copy must never replace a catalog photo.
write(staging .. hdr, 'second copy')
local override = 'Merged rejected · kept source RAW(s)'
decide(hdr .. '\treject\t\t' .. override, 'A.ARW\tpick\t3\t', 'B.ARW\tnone\t\t')
Sync.checkAndOffer({})
eq('no reimport', #F.catalog.photos, 4)
eq('second copy untouched', read(staging .. hdr), 'second copy')
eq('original untouched', read(shoot .. hdr), 'HDR')
eq('override rejects merge', merged.pickStatus, -1)
eq('override clears phone stars', merged.rating, nil)
eq('override note', merged.caption, override .. '\nEvening light.')
eq('override has no reject keyword', merged.keywords['Cull > Burst reject'] or merged.keywords['Cull > Merged source'], nil)
eq('picked source', a.pickStatus, 1)
eq('source caption restored', a.caption, 'My caption.')
eq('rescued source keyword removed', a.keywords['Cull > Merged source'], nil)
eq('unflagged source caption cleared', b.caption, '')
eq('unflagged source keyword removed', b.keywords['Cull > Merged source'], nil)
decide(hdr .. '\tpick\t5\t', 'A.ARW\treject\t\t' .. note)
Sync.checkAndOffer({})
eq('override removed', merged.caption, 'Evening light.')

-- A source saved with its merge: no flag, still tagged. One rejected by an earlier sync is unflagged; your own
-- pick stays.
eq('rejected before', a.pickStatus, -1)
decide('A.ARW\tnone\t\t' .. note, 'B.ARW\tnone\t\t' .. note, 'C.ARW\tnone\t\t' .. note)
Sync.checkAndOffer({})
for name, photo in pairs({ rejected = a, unflagged = b }) do
    eq(name .. ' source ends unflagged', photo.pickStatus, 0)
    eq(name .. ' source tagged', photo.keywords['Cull > Merged source'], true)
    eq(name .. ' source noted', contains(photo.caption, note), true)
end
eq('source received', contains(report('receipt'), 'A.ARW\tapplied\tnone'), true)
eq('own pick kept on a source', manual.pickStatus, 1)
eq('sources collection', F.catalog.collections['Merge sources'] ~= nil, true)
decide('B.ARW\tnone\t\t', 'C.ARW\tnone\t\t')
Sync.checkAndOffer({})
eq('cleared source untagged', b.keywords['Cull > Merged source'], nil)

-- Reject a new panorama and its source. Apply using the remote entry point.
local pano = 'B-pAnO.DNG'
write(staging .. pano, 'panorama')
decide(pano .. '\treject\t\t', 'B.ARW\treject\t\tMerged into ' .. pano, 'A.ARW\treject\t\t' .. burst)
Sync.checkAndOffer({}, { interactive = false, remote = { token = 'test' } })
local completed = F.http.posts[#F.http.posts].body
eq('remote import count', contains(completed, '"imported_merges":1'), true)
eq('panorama moved', read(shoot .. pano), 'panorama')
eq('panorama rejected', F.catalog.photos[5].pickStatus, -1)
eq('rejected merge gets no preview', #F.thumbnails, 1)
eq('panorama source rejected', b.pickStatus, -1)
eq('panorama source tagged', b.keywords['Cull > Merged source'], true)
eq('switch back to burst', a.keywords['Cull > Burst reject'], true)
eq('source tag removed on switch', a.keywords['Cull > Merged source'], nil)

-- Rejecting everything sends blank notes, even for sources that used to be tagged.
decide(pano .. '\treject\t\t', 'B.ARW\treject\t\t')
Sync.checkAndOffer({})
eq('plain reject keeps source rejected', b.pickStatus, -1)
eq('plain reject clears source note', b.caption, '')
eq('plain reject clears source tag', b.keywords['Cull > Merged source'], nil)

-- No staged file, a regular DNG, and a shoot absent from the catalog stay unmatched.
write(staging .. 'plain.dng', 'ordinary')
files.createDirectory(Sync.INBOX .. '/merges/misc/Trip')
local other = Sync.INBOX .. '/merges/misc/Trip/C-HDR.dng'
write(other, 'another shoot')
write(decisions, Core.DECISIONS_HEADER .. '\nTrip\tC-HDR.dng\tpick\t4\t\n'
    .. folder .. '\tplain.dng\tpick\t3\t\n' .. folder .. '\tmissing-HDR.dng\tpick\t4\t\n')
Sync.checkAndOffer({})
eq('no imports for unmatched files', #F.catalog.photos, 5)
eq('all three reported missing', select(2, report('receipt'):gsub('\tmissing\t', '')), 3)
eq('ordinary DNG untouched', read(staging .. 'plain.dng'), 'ordinary')
eq('other shoot untouched', read(other), 'another shoot')

local existing = 'D-HDR.dng'
write(shoot .. existing, 'original')
write(staging .. existing, 'new')
decide(existing .. '\tpick\t4\t')
Sync.checkAndOffer({})
eq('existing file imported in place', F.catalog.photos[6].path, shoot .. existing)
eq('existing bytes preserved', read(shoot .. existing), 'original')
eq('staged bytes preserved', read(staging .. existing), 'new')

local retry = 'E-HDR.dng'
write(staging .. retry, 'retry')
decide(retry .. '\tpick\t4\t')
for _, failure in ipairs({ 'failMove', 'failImport' }) do
    F[failure] = true
    Sync.checkAndOffer({})
    F[failure] = false
    eq(failure .. ' names the photo', contains(message(), 'AI Cull Sync error:') and contains(message(), retry), true)
    eq(failure .. ' preserves input', files.exists(decisions), 'file')
    eq(failure .. ' leaves staged DNG', read(staging .. retry), 'retry')
    eq(failure .. ' leaves no destination', files.exists(shoot .. retry), false)
    eq(failure .. ' leaves no catalog entry', #F.catalog.photos, 6)
end
Sync.checkAndOffer({})
eq('retry imports and applies', F.catalog.photos[7].rating, 4)
eq('retry archived input', files.exists(decisions), false)

-- A non-date shoot can be nested anywhere in Pictures. Two matching folders are ambiguous.
local trip = root .. '/Pictures/Travel/Trip/'
files.createDirectory(trip)
F.catalog.photos = { F.photo(trip .. 'C.ARW'), F.photo(root .. '/Pictures/Other/Trip/X.ARW') }
write(decisions, Core.DECISIONS_HEADER .. '\nTrip\tC-HDR.dng\tpick\t4\t\n')
Sync.checkAndOffer({})
eq('ambiguous folder leaves merge staged', read(other), 'another shoot')
eq('ambiguous folder reports missing', contains(report('receipt'), 'C-HDR.dng\tmissing'), true)
table.remove(F.catalog.photos)
write(decisions, Core.DECISIONS_HEADER .. '\nTrip\tC-HDR.dng\tpick\t4\t\n')
F.progressCanceled = true
Sync.checkAndOffer({})
eq('canceled before import leaves merge staged', read(other), 'another shoot')
eq('canceled before import leaves decisions', files.exists(decisions), 'file')
F.progressCanceled = false
Sync.checkAndOffer({})
eq('misc merge imported alongside source', F.catalog.photos[2].path, trip .. 'C-HDR.dng')
eq('misc merge decision applied', F.catalog.photos[2].rating, 4)

-- Staging is the queue: merges nobody has culled import too, unflagged, with nothing else waiting.
os.execute('rm -rf "' .. Sync.INBOX .. '/merges" "' .. shoot .. '"')
files.createDirectory(shoot)
files.createDirectory(staging)
local stray = F.photo(root .. '/2026/' .. folder .. '/S.ARW')
local source = F.photo(shoot .. 'F.ARW')
F.catalog.photos = { source, stray }
Sync.LIBRARY = root .. '/Pictures/'         -- so the stray folder of the same name is not a rival
for _, name in ipairs({ 'F-HDR.dng', 'G-Pano.dng', 'H-HDR.dng.tmp.dng', 'I.dng' }) do write(staging .. name, name) end
files.createDirectory(Sync.INBOX .. '/merges/2025/2025-01-01')
write(Sync.INBOX .. '/merges/2025/2025-01-01/Z-HDR.dng', 'no shoot')
os.remove(Sync.INBOX .. '/' .. Core.PEOPLE_FILE)
F.dialog.answers = { 'cancel' }
Sync.checkAndOffer({})
eq('offer counts the merges', contains(F.dialog.confirms[#F.dialog.confirms], '2 new HDR or panorama merges'), true)
eq('declining imports nothing', #F.catalog.photos, 2)
F.failImport = true
Sync.checkAndOffer({})
F.failImport = false
eq('failed import stays queued', read(staging .. 'F-HDR.dng'), 'F-HDR.dng')
eq('failed import is reported', contains(message(), '2 merged photo(s) could not be imported'), true)
Sync.checkAndOffer({}, { interactive = false, remote = { token = 'test' } })
completed = F.http.posts[#F.http.posts].body
eq('both imported', contains(completed, '"imported_merges":2'), true)
eq('shoot missing from the catalog is mentioned', contains(completed, '1 merged photo(s) are waiting'), true)
eq('imported beside the source', F.catalog.photos[3].path, shoot .. 'F-HDR.dng')
eq('imported unflagged', F.catalog.photos[3].pickStatus or 0, 0)
eq('source left alone', source.pickStatus or 0, 0)
eq('partial render untouched', read(staging .. 'H-HDR.dng.tmp.dng'), 'H-HDR.dng.tmp.dng')
eq('ordinary DNG in staging untouched', read(staging .. 'I.dng'), 'I.dng')
Sync.checkAndOffer({}, { interactive = false, remote = { token = 'test' } })
eq('second run has nothing to do', contains(F.http.posts[#F.http.posts].body, '"event":"nothing"'), true)
eq('no duplicates', #F.catalog.photos, 4)

-- A decision sent after the import still lands on it.
decide('F-HDR.dng\tpick\t4\t')
Sync.checkAndOffer({})
eq('later pick applies', F.catalog.photos[3].pickStatus, 1)

os.execute('rm -rf "' .. root .. '"')
print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
