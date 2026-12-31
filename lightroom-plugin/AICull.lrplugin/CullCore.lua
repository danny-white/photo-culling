--[[
  AI Cull Sync rules for inbox rows, Passport addresses, and photo matching.
  Caption, flag, rating, and People keyword changes are also decided here.
  The rules run under Lua 5.1 without Lightroom.
]]

local M = {}

-- Reported to the Photo Workflow agent. Lightroom keeps modules loaded until the plug-in is reloaded, so
-- this is the version that is running; Info.lua on disk is the version that is installed.
M.VERSION          = '2.9.0'

M.AI_FILE          = 'pending.tsv'
M.WAITING_FILE     = 'pending-waiting.tsv'
M.DECISIONS_FILE   = 'cull-decisions.tsv'
M.DECISIONS_HEADER = '#cull-decisions v1'
M.ADD_FILE         = 'lightroom-add.tsv'
M.ADD_HEADER       = '#cull-add v1'
M.RECEIPT_HEADER   = '#cull-receipt v1'
M.CATALOG_HEADER   = '#cull-catalog v1'
M.REPAIR_FILE      = 'caption-repair.tsv'
M.REPAIR_HEADER    = '#caption-repair v1'
M.YOURS_1DEC       = 'yours-1dec'
M.PEOPLE_FILE      = 'people.tsv'
M.PEOPLE_HEADER    = '#people v1'
M.SYNCED_HEADER    = '#aicull-synced v1'
M.PEOPLE_PARENT    = 'People'                       -- the keyword the named people go under
M.NOTE_PREFIX      = 'Burst reject \194\183 kept '   -- "Burst reject · kept " (UTF-8 middle dot)
M.MERGED_PREFIX    = 'Merged into '
M.MERGE_OVERRIDE   = 'Merged rejected · kept source RAW(s)'

-- Stored in the hidden aiCaption field once a caption is settled as yours (you kept it at the
-- first v2 sync, or edited the AI's sentence). The AI then never writes into it again, unless
-- you clear the caption.
M.YOURS = '[yours]'

local PICK = { pick = 1, reject = -1, none = 0 }

local function chomp(line)
    return (line:gsub('\r$', ''))
end

-- AI rows (photo_cull.py export --plugin-data):
--   shootFolder \t filename \t colorLabel \t kw1|kw2|... \t caption
-- colorLabel is parsed but never applied (v2.2: no colour labels in Lightroom).
function M.parseAILine(line)
    line = chomp(line)
    if line == '' or line:sub(1, 1) == '#' then return nil end
    local folder, fname, label, kwstr, caption =
        line:match('^([^\t]+)\t([^\t]+)\t([^\t]*)\t([^\t]*)\t([^\t]*)$')
    if not folder then return nil end
    local kws = {}
    for kw in kwstr:gmatch('[^|]+') do kws[#kws + 1] = kw end
    return folder .. '/' .. fname,
        { folder = folder, fname = fname, label = label, keywords = kws, caption = caption or '' }
end

function M.isOtherInboxHeader(line)
    return line ~= nil and (line:match('^#cull%-') or line:match('^#people') or line:match('^#caption%-repair')) ~= nil
end

function M.isRepairHeader(line)
    return line ~= nil and chomp(line) == M.REPAIR_HEADER
end

function M.parseRepairLine(line)
    line = chomp(line)
    if line:sub(1, 1) == '#' then return nil end
    -- An optional 4th field, `yours-1dec`, marks a photo whose 29 Nov junk the 1 Dec sync took for
    -- Danny's edit (2.3 stored [yours] over the junk marker). The PC knows these from the receipts.
    local folder, fname, caption, rest = line:match('^([^\t]+)\t([^\t]+)\t([^\t]+)(.*)$')
    if not folder or not caption:find('%S') then return nil end
    if rest ~= '' and rest ~= '\t' .. M.YOURS_1DEC then return nil end
    return folder .. '/' .. fname, { caption = caption, yoursJunk = rest ~= '' }
end

-- Return the host only for a credential-free SMB URL. Brackets are URL syntax for IPv6.
function M.passportHost(url)
    if type(url) ~= 'string' then return nil end
    local authority = url:match('^smb://([^/]+)/[%w._~%%%-]+$')
    if not authority then return nil end
    local ipv6 = authority:match('^%[([%x:%.]+)%]$')
    if ipv6 and ipv6:find(':', 1, true) then return ipv6 end
    return authority:match('^[%w_][%w_.%-]*$')
end

-- The name to test with nc before mounting. Finder often mounts through a Bonjour service name
-- (MyCloudEX2Ultra._smb._tcp.local), which only Finder can resolve; the NAS answers on the
-- plain mDNS name (MyCloudEX2Ultra.local). Checked on Danny's Mac, 2 Dec 2026.
function M.reachableHost(host)
    if type(host) ~= 'string' then return nil end
    local instance = host:match('^(.+)%._[%w%-]+%._tcp%.local%.?$')
    return instance and (instance .. '.local') or host
end

function M.mountEntry(mounts, mountPoint)
    if type(mounts) ~= 'string' or type(mountPoint) ~= 'string' then return nil end
    for line in mounts:gmatch('[^\n]+') do
        local source, target, fs = line:match('^(.-) on (.-) %(([^,)]+)')
        if target == mountPoint then
            return { source = source, fs = fs }
        end
    end
end

function M.smbSourceHost(source)
    if type(source) ~= 'string' then return nil end
    local authority, share = source:match('^//([^/]+)/([^/]+)$')
    if not authority then return nil end
    authority = authority:gsub('^.*@', '')
    share = share:gsub('[^%w._~%%%-]', function(c) return string.format('%%%02X', c:byte()) end)
    return M.passportHost('smb://' .. authority .. '/' .. share)
end

function M.parsePassportMount(mounts)
    local entry = M.mountEntry(mounts, '/Volumes/Passport')
    if entry and entry.fs == 'smbfs' then
        local authority, share = entry.source:match('^//([^/]+)/([^/]+)$')
        if authority then
            authority = authority:gsub('^.*@', '')
            share = share:gsub('[^%w._~%%%-]', function(c) return string.format('%%%02X', c:byte()) end)
            local url = 'smb://' .. authority .. '/' .. share
            if M.passportHost(url) then return url end
        end
    end
end

-- Only leaf names from the decision file may become parts of a disk path.
local function isLeaf(name)
    return type(name) == 'string' and name ~= '' and name ~= '.' and name ~= '..'
        and not name:find('[/\\%c]')
end

function M.originalPath(library, folder, file)
    if not isLeaf(folder) or not isLeaf(file) then return nil end
    local year = folder:match('^(%d%d%d%d)')
    if not year then return nil end
    return library:gsub('/+$', '') .. '/' .. year .. '/' .. folder .. '/' .. file
end

function M.photoKey(path)
    local folder, file = (path or ''):match('([^/\\]+)[/\\]([^/\\]+)$')
    return folder and folder .. '/' .. file
end

function M.isMergedDng(file)
    if not isLeaf(file) then return false end
    local kind = file:lower():match('%-(%a+)%.dng$')
    return kind == 'hdr' or kind == 'pano'
end

function M.stagedMergePath(inboxDir, folder, file)
    if not isLeaf(folder) or not M.isMergedDng(file) then return nil end
    local year = folder:match('^%d%d%d%d') or 'misc'
    return inboxDir:gsub('/+$', '') .. '/merges/' .. year .. '/' .. folder .. '/' .. file
end

-- Catalog paths for one shoot. Never guess between same-named folders on different volumes.
function M.targetFolderPath(paths)
    local directory
    for _, path in ipairs(paths) do
        local parent = path:match('^(.+)[/\\][^/\\]+$')
        if parent and directory and parent ~= directory then return nil end
        directory = parent or directory
    end
    return directory
end

-- Phone rows (Culling Bay Mobile's Send):
--   shootFolder \t filename \t pick|reject|none \t stars or empty \t note or empty
function M.parseDecisionLine(line)
    line = chomp(line)
    if line == '' or line:sub(1, 1) == '#' then return nil end
    local folder, fname, flag, stars, note =
        line:match('^([^\t]*)\t([^\t]*)\t([^\t]*)\t([^\t]*)\t?(.*)$')
    if not folder or fname == '' or PICK[flag] == nil then return nil end
    return folder .. '/' .. fname, {
        folder = folder, fname = fname, flag = flag, pick = PICK[flag],
        stars = tonumber(stars), note = note or '',
    }
end

-- The version is a comment so older plug-ins skip it without adding it to the caption.
function M.parseDecisionVersion(line)
    local folder, fname, token = chomp(line):match('^#version\t([^\t]+)\t([^\t]+)\t([a-f0-9]+)$')
    if token and #token == 32 then return folder .. '/' .. fname, token end
end

function M.isDecisionsHeader(line)
    return line ~= nil and chomp(line) == M.DECISIONS_HEADER
end

-- Photos to add to Lightroom whatever their flag (Culling Bay's "Add to Lightroom"):
--   shootFolder \t filename
function M.parseAddLine(line)
    local folder, fname = chomp(line):match('^([^\t]+)\t([^\t]+)$')
    if not folder or folder:sub(1, 1) == '#' then return nil end
    return folder .. '/' .. fname, { folder = folder, fname = fname }
end

function M.isAddHeader(line)
    return line ~= nil and chomp(line) == M.ADD_HEADER
end

function M.isPeopleHeader(line)
    return line ~= nil and chomp(line) == M.PEOPLE_HEADER
end

-- A set of names as a list: split on '|', trimmed, no empty names, one of each (case aside),
-- in the order given. nil or '' is the empty set.
function M.parsePeopleSet(str)
    local names, seen = {}, {}
    for name in (str or ''):gmatch('[^|]+') do
        name = name:match('^%s*(.-)%s*$')
        local lower = name:lower()
        if name ~= '' and not seen[lower] then
            seen[lower] = true
            names[#names + 1] = name
        end
    end
    return names
end

-- ... and back: the pipe-joined string kept in the hidden peopleSet field, names in alphabetical
-- order (case aside) so equal sets give equal strings. nil for the empty set, which clears the field.
function M.serializePeopleSet(names)
    local list = M.parsePeopleSet(table.concat(names or {}, '|'))
    if #list == 0 then return nil end
    table.sort(list, function(a, b)
        local x, y = a:lower(), b:lower()
        if x ~= y then return x < y end
        return a < b
    end)
    return table.concat(list, '|')
end

-- People rows (Culling Bay's people.tsv, review/people.py): the named people in each photo
--   shootFolder \t filename \t name1|name2|...
-- The names are empty when the last person was taken off the photo; the row stays so that the
-- keyword this plugin added can be removed.
function M.parsePeopleLine(line)
    line = chomp(line)
    if line == '' or line:sub(1, 1) == '#' then return nil end
    local folder, fname, namestr = line:match('^([^\t]*)\t([^\t]*)\t?([^\t]*)')
    if not folder or fname == '' then return nil end
    return folder .. '/' .. fname,
        { folder = folder, fname = fname, names = M.parsePeopleSet(namestr) }
end

-- A fallback needs exactly one catalog photo with this folder and stem.
-- An exact People row always takes precedence.
function M.peopleTwins(peopleByKey, catalogKeys)
    local function stem(key)
        local folder, file = key:match('^([^/]+)/(.+)$')
        local base = file and file:match('^(.+)%.[^.]+$')
        return base and (folder .. '/' .. base:lower())
    end

    local exact, byStem = {}, {}
    for _, key in ipairs(catalogKeys) do
        exact[key] = true
        local base = stem(key)
        if base then
            if byStem[base] == nil then byStem[base] = key else byStem[base] = false end
        end
    end

    local sources = {}
    for key in pairs(peopleByKey) do
        if not exact[key] then sources[#sources + 1] = key end
    end
    table.sort(sources)
    local twins = {}
    for _, key in ipairs(sources) do
        local twin = byStem[stem(key)]
        if twin and not peopleByKey[twin] then
            local names = twins[twin] or {}
            for _, name in ipairs(peopleByKey[key].names) do names[#names + 1] = name end
            twins[twin] = names
        end
    end
    return twins
end

local function lowerSet(names)
    local set = {}
    for _, name in ipairs(names or {}) do set[name:lower()] = true end
    return set
end

--[[
  peopleChanges(desired, previouslySet, current) -> add, remove   (all three are lists of names)

    desired        the names Culling Bay says are in the photo now
    previouslySet  the names this plugin set last time (the hidden peopleSet field)
    current        the names under People that the photo holds now

  add     desired names the photo does not hold
  remove  names the photo holds that this plugin set last time and that are no longer desired

  Names are compared without regard to case (Lightroom's keywords are not case-sensitive, so
  renaming "alex" to "Alex" must not remove the keyword it just matched). A keyword the plugin
  did not set is never in `remove`, whatever the photo holds, so what you add by hand stays. A name
  that was set last time and is no longer on the photo (you removed it by hand) is not in `remove`
  either: there is nothing to take off.
]]
function M.peopleChanges(desired, previouslySet, current)
    local want, mine, have = lowerSet(desired), lowerSet(previouslySet), lowerSet(current)
    local add, remove, seen = {}, {}, {}
    for _, name in ipairs(desired or {}) do
        local lower = name:lower()
        if not have[lower] and not seen[lower] then
            seen[lower] = true
            add[#add + 1] = name
        end
    end
    seen = {}
    for _, name in ipairs(current or {}) do
        local lower = name:lower()
        if mine[lower] and not want[lower] and not seen[lower] then
            seen[lower] = true
            remove[#remove + 1] = name
        end
    end
    return add, remove
end

--[[
  peoplePlan(desired, stored, current) -> plan or nil

    stored   the hidden peopleSet field (a pipe-joined string, or nil)

  nil when there is nothing to do: the desired set is what the plugin set last time and the photo
  holds all of it. Otherwise { add = {...}, remove = {...}, store = string or nil }: `store` is the
  new peopleSet, the desired set, and is what the next sync compares against.
]]
function M.peoplePlan(desired, stored, current)
    local previous = M.parsePeopleSet(stored)
    local add, remove = M.peopleChanges(desired, previous, current)
    local store = M.serializePeopleSet(desired)
    if #add == 0 and #remove == 0 and store == M.serializePeopleSet(previous) then return nil end
    return { add = add, remove = remove, store = store }
end

-- Whether the names Culling Bay wants differ from the ones this plugin set last time. A cheap
-- check that reads no keywords: it is what the launch offer counts.
function M.peopleDiffers(desired, stored)
    return M.serializePeopleSet(desired) ~= M.serializePeopleSet(M.parsePeopleSet(stored))
end

function M.rejectKeyword(note)
    if note:sub(1, #M.MERGED_PREFIX) == M.MERGED_PREFIX then return 'Merged source' end
    if note:sub(1, #M.NOTE_PREFIX) == M.NOTE_PREFIX then return 'Burst reject' end
end

-- The override belongs to the DNG itself and carries no source or burst keyword.
local function isDecisionNote(line)
    return M.rejectKeyword(line) ~= nil or line == M.MERGE_OVERRIDE
end

-- A source RAW saved with its merge is unflagged and keeps its note, and so its keyword.
function M.decisionNote(dec)
    if dec.flag == 'none' and dec.note:sub(1, #M.MERGED_PREFIX) == M.MERGED_PREFIX then return dec.note end
    if dec.flag ~= 'reject' and isDecisionNote(dec.note) then return '' end
    return dec.note
end

-- Splits a caption into the plugin's note line (when its first line is one) and the rest.
local function splitNote(caption)
    local first, rest = caption:match('^([^\n]*)\n(.*)$')
    if not first then first, rest = caption, '' end
    if isDecisionNote(chomp(first)) then
        return chomp(first), rest, first:sub(-1) == '\r' and '\r\n' or '\n'
    end
    return nil, caption
end

local function trim(text)
    return text:match('^%s*(.-)%s*$')
end

function M.isJunkCaption(stored)
    return type(stored) == 'string' and stored:find('\t', 1, true) ~= nil
end

-- What the 29 Nov junk (\t, you\t, you\tyou, \tyou, phone\t) looks like after Lightroom trims it.
M.JUNK_LEFTOVERS = { [''] = true, you = true, phone = true, ['you\tyou'] = true, ['you you'] = true }

-- A photo the 1 Dec sync marked [yours] while its caption was still only junk. Only rows the PC
-- flags yours-1dec are asked, so a caption Danny wrote himself is never in question.
function M.isMarkedYoursJunk(caption, stored)
    if stored ~= M.YOURS then return false end
    local _, body = splitNote(caption or '')
    return M.JUNK_LEFTOVERS[trim(body)] == true
end

-- Returns the caption to write (nil to leave it), the new hidden field, and a receipt reason.
-- yoursJunk: the repair row is flagged yours-1dec (see parseRepairLine).
function M.repairCaption(caption, junk, sentence, yoursJunk)
    if junk == M.YOURS and yoursJunk then
        if not sentence or not sentence:find('%S') then return nil, junk, 'no AI sentence' end
        if not M.isMarkedYoursJunk(caption, junk) then return nil, junk, 'caption no longer matches the junk text' end
        local note, _, separator = splitNote(caption or '')
        return (note and (note .. separator) or '') .. sentence, sentence, 'restored AI sentence (marked yours on 1 Dec)'
    end
    if not M.isJunkCaption(junk) then return nil, junk, 'no junk AI caption' end
    if not sentence or not sentence:find('%S') then return nil, junk, 'no AI sentence' end
    local note, body, separator = splitNote(caption or '')
    local trimmedBody, trimmedJunk = trim(body), trim(junk)
    local prefix = note and (note .. separator) or ''
    if trimmedBody == '' or trimmedBody == trimmedJunk then
        return prefix .. sentence, sentence, 'restored AI sentence'
    end

    local startAt, endAt = body:find(junk, 1, true)
    if startAt and body:find(junk, startAt + 1, true) then
        return nil, nil, 'more than one possible match'
    end

    -- Trimming can remove a tab at the edge of the caption. Match the surviving word
    -- at that edge only. A tab that vanished entirely gives no position to replace.
    if not startAt and trimmedJunk ~= '' then
        local first = body:find('%S')
        local last = #body - #body:match('%s*$')
        local headEnd, tailStart = first + #trimmedJunk - 1, last - #trimmedJunk + 1
        if junk:match('^%s') and body:sub(first, headEnd) == trimmedJunk
            and body:sub(headEnd + 1, headEnd + 1):match('[%s%p]') then
            startAt, endAt = first, headEnd
        elseif junk:match('%s$') and body:sub(tailStart, last) == trimmedJunk
            and body:sub(tailStart - 1, tailStart - 1):match('[%s%p]') then
            startAt, endAt = tailStart, last
        end
    end
    if not startAt then return nil, nil, 'caption no longer matches the junk text' end
    return prefix .. body:sub(1, startAt - 1) .. sentence .. body:sub(endAt + 1), sentence, 'restored AI sentence'
end

--[[
  mergeCaption(current, prevAI, newAI, note, firstSync) -> caption, aiToStore, status

    current   the caption in Lightroom now ('' or nil when empty)
    prevAI    the hidden aiCaption field: the AI sentence this plugin last wrote, M.YOURS, or nil
              (nil = never written by v2)
    newAI     the incoming AI sentence; nil or '' = no AI change for this photo
    note      nil = no phone decision, leave any note line as it is; '' = remove the note line;
              otherwise the note line to set
    firstSync what to do with a caption v2 has no record of writing that differs from newAI:
              'replace' (treat it as an old AI caption) or 'keep' (treat it as yours)

  status: 'unchanged' | 'written' | 'replaced' | 'adopted' | 'kept_yours' |
          'kept_edited' | 'kept_unknown'. The last two are reported in the receipt.
]]
function M.mergeCaption(current, prevAI, newAI, note, firstSync)
    current = current or ''
    local noteLine, body = splitNote(current)
    local store, status = prevAI, 'unchanged'

    if newAI and newAI ~= '' then
        if prevAI == M.YOURS then
            if body == '' then
                body, store, status = newAI, newAI, 'written'   -- you cleared it; the AI may fill it
            else
                status = 'kept_yours'
            end
        elseif prevAI and prevAI ~= '' then
            local s, e = body:find(prevAI, 1, true)
            if s then
                if prevAI ~= newAI then
                    body = body:sub(1, s - 1) .. newAI .. body:sub(e + 1)
                    status = 'replaced'
                end
                store = newAI
            else
                store, status = M.YOURS, 'kept_edited'          -- you edited the AI's sentence
            end
        elseif body == '' then
            body, store, status = newAI, newAI, 'written'
        elseif body == newAI then
            store, status = newAI, 'adopted'
        elseif firstSync == 'replace' then
            body, store, status = newAI, newAI, 'replaced'
        else
            store, status = M.YOURS, 'kept_unknown'
        end
    end

    if note ~= nil then
        noteLine = (note ~= '') and note or nil
    end
    local out = body
    if noteLine then
        out = (body ~= '') and (noteLine .. '\n' .. body) or noteLine
    end
    return out, store, status
end

--[[
  decideFlag(current, mine, target) -> action, newMine
  decideStars has the same shape, for the star rating.

    current  Lightroom's value now: pickStatus 1 / 0 / -1, or rating 0-5 (nil = 0)
    mine     the value this plugin last set (hidden field), or nil
    target   the phone's value (stars: nil = no Hero, which means 0)

  action: 'already' (nothing to write), 'set' (write target), 'kept' (a value you set by hand,
  left alone and reported). The plugin only overwrites what it set itself.
]]
local function decide(current, mine, target)
    current, target = current or 0, target or 0
    if current == target then return 'already', mine end
    if target == 0 and mine == nil then return 'already', mine end   -- nothing of ours to remove
    if current == 0 or (mine ~= nil and mine == current) then
        if target == 0 then return 'set', nil end
        return 'set', target
    end
    return 'kept', mine
end

M.decideFlag  = decide
M.decideStars = decide

--[[
  What the last complete sync covered, kept on the Mac, so a quick sync can tell which shoots have
  something new without asking Lightroom about every photo:
    #aicull-synced v1
    #catalog \t <path of the catalog it describes>
    #waiting \t folder \t photos     a shoot with rows for photos Lightroom did not have, and how many
                                     photos it held then: worth another look once that number changes
    <people.tsv as it was applied>
]]
function M.syncedText(catalogPath, waiting, peopleData)
    local lines = { M.SYNCED_HEADER, '#catalog\t' .. catalogPath }
    local folders = {}
    for folder in pairs(waiting) do folders[#folders + 1] = folder end
    table.sort(folders)
    for _, folder in ipairs(folders) do
        lines[#lines + 1] = '#waiting\t' .. folder .. '\t' .. waiting[folder]
    end
    return table.concat(lines, '\n') .. '\n' .. (peopleData or '')
end

-- nil when the text is not a whole record of this catalog.
function M.parseSynced(text, catalogPath)
    if type(text) ~= 'string' then return nil end
    local first = M.SYNCED_HEADER .. '\n#catalog\t' .. catalogPath .. '\n'
    if text:sub(1, #first) ~= first then return nil end
    local waiting, at = {}, #first + 1
    while true do
        local folder, count, after = text:match('^#waiting\t([^\t\n]+)\t(%d+)\n()', at)
        if not folder then break end
        waiting[folder], at = tonumber(count), after
    end
    return { waiting = waiting, people = text:sub(at) }
end

-- The shoots whose People rows differ between two copies of people.tsv: { folder = true }.
function M.changedPeopleFolders(before, after)
    local changed = {}
    if before == after then return changed end
    local function rows(text)
        local set = {}
        for line in text:gmatch('[^\n]+') do
            line = chomp(line)
            if line:sub(1, 1) ~= '#' then set[line] = true end
        end
        return set
    end
    local old, new = rows(before), rows(after)
    for _, pair in ipairs({ { old, new }, { new, old } }) do
        for line in pairs(pair[1]) do
            local folder = not pair[2][line] and line:match('^([^\t]+)\t')
            if folder then changed[folder] = true end
        end
    end
    return changed
end

function M.receiptLine(folder, fname, outcome, detail, version)
    return table.concat({ folder, fname, outcome, detail or '', version }, '\t')
end

--[[
  catalogLine(folder, fname, pick, rating, mineFlag, mineStars): one row of the catalog file the
  plugin leaves after every sync, so Culling Bay can show what is already flagged in Lightroom.
    folder \t file \t pickStatus \t rating \t flagBy \t starsBy
  flagBy/starsBy: 'phone' when the value is the one this plugin set from a phone decision,
  'you' when it was set some other way (by hand), '' when there is none.
]]
function M.catalogLine(folder, fname, pick, rating, mineFlag, mineStars)
    pick, rating = pick or 0, rating or 0
    local flagBy = pick ~= 0 and (mineFlag == pick and 'phone' or 'you') or ''
    local starsBy = rating ~= 0 and (mineStars == rating and 'phone' or 'you') or ''
    return table.concat({ folder, fname, tostring(pick), tostring(rating), flagBy, starsBy }, '\t')
end

return M
