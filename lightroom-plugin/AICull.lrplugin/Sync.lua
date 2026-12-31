--[[
  AI Cull Sync 2.5.0 checks the Passport inbox on demand from the Library menu.
  One offer covers phone culls, AI captions and keywords, and People keywords.
  CullCore protects hand-set metadata. A complete sync writes a receipt when needed
  and a whole-catalog read-back. AI rows for absent photos stay in pending-waiting.tsv.
  Mounting Passport is handled outside Lightroom; this plug-in never runs at startup or mounts shares.
  The lightroom:// URL handler runs this same check/apply on explicit request, with no dialogs
  (opts.remote) and reports events to the Mac agent instead.
]]

local LrApplication     = import 'LrApplication'
local LrDate            = import 'LrDate'
local LrDialogs         = import 'LrDialogs'
local LrTasks           = import 'LrTasks'
local LrProgressScope   = import 'LrProgressScope'
local LrStringUtils      = import 'LrStringUtils'
local LrFileUtils       = import 'LrFileUtils'
local LrPathUtils       = import 'LrPathUtils'
local LrUUID            = import 'LrUUID'

local LrLogger          = import 'LrLogger'

local Core = require 'CullCore'
local AddPhotos = require 'AddPhotos'
local Auto = require 'Auto'
local RemoteReport = require 'RemoteReport'

local logger = LrLogger('AICull')
logger:enable('logfile')

local M = {}
M.INBOX               = '/Volumes/Passport/AICullInbox'
M.LIBRARY             = '/Volumes/Passport/Pictures/'   -- the PC merges photos from here only
local COLLECTION_NAME = 'Burst rejects, similar kept'
local SOURCES_NAME    = 'Merge sources'
local BATCH_SIZE      = 100  -- photos per write transaction; yield + update progress between batches
                             -- (the SDK disallows yielding while holding write access, so a batch
                             -- boundary is the only place progress can actually redraw)
local CATALOG_READ    = 1000 -- photos whose flags are read between yields
local PEOPLE_READ_YIELD = 200 -- photos whose keywords are read between yields, before any writing

local function shellQuote(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function shellCommand(...)
    local args = { ... }
    for i, arg in ipairs(args) do args[i] = shellQuote(arg) end
    return table.concat(args, ' ')
end

local function readContents(path)
    local file, err = io.open(path, 'rb')
    if not file then return nil, err end
    local data, readErr = file:read('*a')
    file:close()
    return data, readErr
end

local function writeContents(path, ...)
    local file = assert(io.open(path, 'wb'))
    local ok, err = file:write(...)
    local closed, closeErr = file:close()
    assert(ok, err)
    assert(closed, closeErr)
end

local function inboxExists()
    return LrFileUtils.exists(M.INBOX) == 'directory'
end

local function readMountTable()
    local temp = LrPathUtils.child(LrPathUtils.getStandardFilePath('temp'), 'aicull-' .. LrUUID.generateUUID())
    local ok, mounts = LrTasks.pcall(function()
        local command = 'umask 077; ' .. shellCommand('/sbin/mount') .. ' > ' .. shellQuote(temp)
        if LrTasks.execute(command) == 0 then return readContents(temp) end
    end)
    LrFileUtils.delete(temp)
    if ok then return mounts end
    return nil
end

local function reachInbox()
    local vol = M.INBOX:match('^(/Volumes/[^/]+)')
    if vol then
        local mounts = readMountTable()
        if mounts then
            local entry = Core.mountEntry(mounts, vol)
            if not entry then
                return false, "Passport isn't connected. Connect it on the home network "
                    .. '(or in Finder via Go > Connect to Server) and try again.'
            end
            if entry.fs == 'smbfs' then
                local host = Core.reachableHost(Core.smbSourceHost(entry.source))
                if host and LrTasks.execute(shellCommand('/usr/bin/nc', '-z', '-G', '2', host, '445')
                    .. ' >/dev/null 2>&1') ~= 0 then
                    return false, "Passport is mounted, but the NAS isn't responding. "
                        .. 'Check the NAS connection and try again.'
                end
            end
        end
    end
    if not inboxExists() then
        return false, "The Culling Bay inbox isn't available at " .. M.INBOX
            .. '. Check that Passport is connected and try again.'
    end
    return true
end

-- Keep a batch if it changed while the offer was open or the sync was running.
local function moveToApplied(input, stamp, deferred)
    local temp
    local ok, err = LrTasks.pcall(function()
        local appliedDir = LrPathUtils.child(M.INBOX, 'applied')
        LrFileUtils.createDirectory(appliedDir)
        local dest = LrPathUtils.child(appliedDir, stamp .. '-' .. LrPathUtils.leafName(input.path))
        if readContents(input.path) ~= input.data then error('The inbox file changed during sync.') end
        local done = input.data
        if deferred and next(deferred) then
            local kept, finished = {}, {}
            for line in input.data:gmatch('[^\n]*\n?') do
                if line ~= '' then
                    local row = line:gsub('\n$', '')
                    local key = Core.parseDecisionVersion(row) or Core.parseDecisionLine(row) or Core.parseAddLine(row)
                    if not key or deferred[key] then kept[#kept + 1] = line end
                    if not key or not deferred[key] then finished[#finished + 1] = line end
                end
            end
            temp = input.path .. '.' .. LrUUID.generateUUID() .. '.tmp'
            writeContents(temp, table.concat(kept))
            done = table.concat(finished)
        end
        writeContents(dest, done)
        if readContents(input.path) ~= input.data then error('The inbox file changed during sync.') end
        if temp then
            if LrTasks.execute(shellCommand('/bin/mv', '-f', temp, input.path)) ~= 0 then
                error('Could not keep the remaining decisions.')
            end
        elseif not LrFileUtils.delete(input.path) then
            error('Could not remove the inbox file.')
        end
    end)
    if temp and not ok then LrFileUtils.delete(temp) end
    return ok, err
end

local function writeWaiting(input, lines)
    local path = LrPathUtils.child(M.INBOX, Core.WAITING_FILE)
    local temp = path .. '.' .. LrUUID.generateUUID() .. '.tmp'
    local ok, err = LrTasks.pcall(function()
        table.sort(lines)
        writeContents(temp, table.concat(lines, '\n'), #lines > 0 and '\n' or '')
        local kind = LrFileUtils.exists(path)
        local unchanged = (not kind and not input.path)
            or (kind == 'file' and input.path and readContents(path) == input.data)
        if not unchanged then
            error('The waiting file changed during sync.')
        end
        if LrTasks.execute(shellCommand('/bin/mv', '-f', temp, path)) ~= 0 then
            error('Could not rename the temporary file.')
        end
    end)
    if not ok then LrFileUtils.delete(temp) end
    return ok, err
end

local function publishReport(path, ...)
    local temp = path .. '.' .. LrUUID.generateUUID() .. '.tmp'
    local data = { ... }
    local ok, err = LrTasks.pcall(function()
        writeContents(temp, unpack(data))
        if LrTasks.execute(shellCommand('/bin/mv', '-f', temp, path)) ~= 0 then
            error('Could not rename the temporary report.')
        end
    end)
    if not ok then
        LrFileUtils.delete(temp)
        error(err)
    end
end

local function writeReceipt(dir, stamp, lines)
    local ok, result = LrTasks.pcall(function()
        local appliedDir = LrPathUtils.child(dir, 'applied')
        LrFileUtils.createDirectory(appliedDir)
        local dest = LrPathUtils.child(appliedDir, stamp .. '-receipt.tsv')
        publishReport(dest, Core.RECEIPT_HEADER, '\n', table.concat(lines, '\n'), #lines > 0 and '\n' or '')
        return dest
    end)
    if not ok then return false, tostring(result) end
    return true, result
end

-- What Lightroom holds for every catalog photo after the sync, for Culling Bay: which photos
-- you have already flagged or rated there, so the phone can skip them. Virtual copies share their
-- master's file and are left out.
local function writeCatalog(catalog, photos, dir, stamp)
    local ok, result = LrTasks.pcall(function()
        local lines = { Core.CATALOG_HEADER }
        for first = 1, #photos, CATALOG_READ do
            local part = { unpack(photos, first, math.min(first + CATALOG_READ - 1, #photos)) }
            local raw = catalog:batchGetRawMetadata(part, { 'path', 'isVirtualCopy', 'pickStatus', 'rating' })
            local props = catalog:batchGetPropertyForPlugin(part, _PLUGIN, { 'cullFlag', 'cullStars' })
            for _, photo in ipairs(part) do
                local r, p = raw[photo] or {}, props[photo] or {}
                local folder, fname = (r.path or ''):match('([^/\\]+)[/\\]([^/\\]+)$')
                if folder and not r.isVirtualCopy then
                    lines[#lines + 1] = Core.catalogLine(folder, fname, r.pickStatus, r.rating,
                        tonumber(p.cullFlag), tonumber(p.cullStars))
                end
            end
            LrTasks.yield()
        end
        local appliedDir = LrPathUtils.child(dir, 'applied')
        LrFileUtils.createDirectory(appliedDir)
        local dest = LrPathUtils.child(appliedDir, stamp .. '-catalog.tsv')
        publishReport(dest, table.concat(lines, '\n'), '\n')
        return #lines - 1
    end)
    if not ok then return false, tostring(result) end
    return true, result
end

-- A name for this run's files in applied/, different from any run's before it.
local function newStamp()
    local stamp = LrDate.timeToUserFormat(LrDate.currentTime(), '%Y%m%d-%H%M%S')
    local appliedDir = LrPathUtils.child(M.INBOX, 'applied')
    if LrFileUtils.exists(LrPathUtils.child(appliedDir, stamp .. '-receipt.tsv'))
            or LrFileUtils.exists(LrPathUtils.child(appliedDir, stamp .. '-catalog.tsv')) then
        stamp = stamp .. '-' .. LrUUID.generateUUID()
    end
    return stamp
end

-- Every photo's flag and rating, for Culling Bay. It only reads the catalog. False when Passport is away;
-- otherwise true, whatever came of it.
function M.sendFlags()
    if not reachInbox() then return false end
    local catalog = LrApplication.activeCatalog()
    local ok, info = writeCatalog(catalog, catalog:getAllPhotos(), M.INBOX, newStamp())
    if not ok then logger:warn('flags for Culling Bay: ' .. info) end
    return true
end

local function readInbox(name, parseLine, headerOK, skipped, strict)
    local path = LrPathUtils.child(M.INBOX, name)
    local kind = LrFileUtils.exists(path)
    local input = { rows = {}, count = 0 }
    if not kind then return input end

    local data = kind == 'file' and readContents(path)
    local first = data and data:match('^([^\n]*)')
    if data and headerOK(first) then
        local rows, count = {}, 0
        for line in data:gmatch('[^\n]+') do
            local key, row = parseLine(line)
            if key then
                if not rows[key] then count = count + 1 end
                if strict then row.line = line end
                rows[key] = row
            elseif strict and (Core.isOtherInboxHeader(line) and line ~= first
                or not line:match('^#') and line ~= '\r') then
                data = nil
                break
            end
        end
        if data then
            if name == Core.DECISIONS_FILE then
                for line in data:gmatch('[^\n]+') do
                    local key, version = Core.parseDecisionVersion(line)
                    if key and rows[key] then rows[key].version = version end
                end
            end
            return { rows = rows, count = count, path = path, data = data }
        end
    end
    skipped[#skipped + 1] = name
    input.invalid = true
    return input
end

local function aiHeaderOK(line)
    return not Core.isOtherInboxHeader(line)
end

-- The photos of the shoots in `wanted` ({ folder name = true }), found by walking Lightroom's folders
-- (some 400 of them, against 41,000 photos), and how many each shoot has.
local function shootPhotos(catalog, wanted)
    local photos, counts = {}, {}
    if not next(wanted) then return photos, counts end
    local function walk(folder)
        local name = folder:getName()
        if wanted[name] then
            local direct = folder:getPhotos(false)
            for _, photo in ipairs(direct) do photos[#photos + 1] = photo end
            counts[name] = (counts[name] or 0) + #direct
        end
        for _, child in ipairs(folder:getChildren()) do walk(child) end
    end
    for _, top in ipairs(catalog:getFolders()) do walk(top) end
    return photos, counts
end

-- Find phone cull shoots by walking Lightroom's folders, as at launch in 2.3.
local function phonePhotos(catalog, rows)
    local wanted, photos = {}, {}
    for _, row in pairs(rows) do wanted[row.folder] = true end
    for _, photo in ipairs((shootPhotos(catalog, wanted))) do photos[photo] = true end

    return photos
end

local function peopleWaiting(catalog, photos, namesByPhoto)
    if #photos == 0 then return 0 end
    local props = catalog:batchGetPropertyForPlugin(photos, _PLUGIN, { 'peopleSet' })
    local count = 0
    for _, photo in ipairs(photos) do
        if Core.peopleDiffers(namesByPhoto[photo], (props[photo] or {}).peopleSet) then count = count + 1 end
    end
    return count
end

-- The photo's keywords that are children of the top-level keyword People: their names, and the
-- keywords themselves keyed by lower-case name (what removeKeyword needs). A keyword of the same
-- name anywhere else is not one of ours and is not counted.
local function peopleOnPhoto(photo)
    local names, objs = {}, {}
    for _, kw in ipairs(photo:getRawMetadata('keywords') or {}) do
        local parent = kw:getParent()
        if parent and parent:getName():lower() == Core.PEOPLE_PARENT:lower() and parent:getParent() == nil then
            local name = kw:getName()
            names[#names + 1] = name
            objs[name:lower()] = kw
        end
    end
    return names, objs
end

-- Run fn and turn any error into one that names the photo, so a failed sync says where.
local function try(what, key, fn)
    local ok, err = LrTasks.pcall(fn)
    if not ok then error(string.format('%s on %s: %s', what, key, tostring(err))) end
end

-- Finished HDR and panorama merges wait in <inbox>/merges until a sync imports them, whether or not
-- they have been culled. That folder is the queue. Returns key -> { folder, fname, path }.
local function stagedMerges()
    local found = {}
    local root = LrPathUtils.child(M.INBOX, 'merges')
    if LrFileUtils.exists(root) ~= 'directory' then return found end
    for path in LrFileUtils.recursiveFiles(root) do
        local folder, fname = path:match('([^/]+)/([^/]+)$')
        -- Only the exact place the PC stages a merge counts, so partial renders are never taken.
        if folder and Core.stagedMergePath(M.INBOX, folder, fname) == path then
            found[folder .. '/' .. fname] = { folder = folder, fname = fname, path = path }
        end
    end
    return found
end

-- Quick syncs ---------------------------------------------------------------------------------
-- A full sync looks at every photo and re-checks the keywords of all 16,000 that have a name, which
-- takes over a minute whatever is new. A quick one looks only at the shoots with something new, and
-- applies to those exactly what a full one would. It needs the record the last complete sync left.

local function syncedPath()
    if M.SYNCED then return M.SYNCED end
    local home = LrPathUtils.getStandardFilePath('home')
    return LrPathUtils.child(home, 'Library/Application Support/AI Cull Sync/synced.tsv')
end

local function readSynced(catalogPath)
    local ok, data = LrTasks.pcall(readContents, syncedPath())
    return ok and data and Core.parseSynced(data, catalogPath) or nil
end

-- The shoots a quick sync has to look at: { folder name = true }.
local function newShoots(catalog, synced, input)
    local scope = Core.changedPeopleFolders(synced.people, input.people.data or synced.people)
    for _, rows in ipairs({ input.decisions.rows, input.adds.rows, input.pending.rows, input.merges }) do
        for _, row in pairs(rows) do scope[row.folder] = true end
    end
    local _, counts = shootPhotos(catalog, synced.waiting)
    for folder, before in pairs(synced.waiting) do
        if (counts[folder] or 0) ~= before then scope[folder] = true end
    end
    return scope
end

-- Remember what this complete sync covered. A failure only means the next quick sync does more.
-- work.scope: the shoots it looked at, or nil for all of them.
local function recordSynced(catalog, catalogPath, work)
    if not Auto.enabled() then
        -- Off: no quick sync will read a record, and one kept from before would miss what this sync did.
        LrTasks.pcall(function()
            if LrFileUtils.exists(syncedPath()) then LrFileUtils.delete(syncedPath()) end
        end)
        return
    end
    if work.people.invalid then return end
    local ok, err = LrTasks.pcall(function()
        local waiting = {}
        for folder in pairs(work.scope and work.synced.waiting or {}) do
            if not work.scope[folder] then waiting[folder] = true end
        end
        local have = {}
        for _, key in ipairs(work.catalogKeys) do have[key] = true end
        for key, row in pairs(work.people.rows) do
            if #row.names > 0 and not have[key] then waiting[row.folder] = true end
        end
        for key, row in pairs(work.aiByKey) do
            if not have[key] then waiting[row.folder] = true end
        end
        local _, counts = shootPhotos(catalog, waiting)
        for folder in pairs(waiting) do waiting[folder] = counts[folder] or 0 end
        local path = syncedPath()
        LrFileUtils.createAllDirectories(LrPathUtils.parent(path))
        publishReport(path, Core.syncedText(catalogPath, waiting,
            work.people.data or work.synced and work.synced.people))
    end)
    if not ok then
        logger:warn('could not record the sync: ' .. tostring(err))
        LrFileUtils.delete(syncedPath())
    end
end

local function heldText(n)
    return string.format('%d merged photo(s) are waiting: Lightroom has no single folder for their shoot.', n)
end

-- Commit the import before reading or changing metadata on the new LrPhoto.
-- A failed catalog transaction doesn't undo a filesystem move.
local function importMerge(catalog, target)
    local staged, dest = target.staged, target.dest
    local moved, photo
    local ok, err = LrTasks.pcall(function()
        catalog:withWriteAccessDo('AI Cull: import merged DNG', function()
            local kind = LrFileUtils.exists(dest)
            if not kind then
                local reason
                moved, reason = LrFileUtils.move(staged, dest)
                assert(moved, reason or 'Could not move staged DNG to ' .. dest)
            elseif kind ~= 'file' then
                error('Expected a file at ' .. dest)
            end
            photo = assert(catalog:addPhoto(dest), 'Could not import ' .. dest)
        end, { timeout = 60 })
        assert(photo, 'Catalog write access unavailable')
    end)
    if not ok then
        if moved and not LrFileUtils.move(dest, staged) then
            error(tostring(err) .. ' Could not return the DNG to staging. Check ' .. dest)
        end
        error(err)
    end
    return photo
end

local function apply(context, work)
    local catalog = work.catalog
    local targets = work.targets
    local decRows = work.decisions.count
    local peopleRows = work.people.count
    local progress = LrProgressScope { title = 'Syncing with Culling Bay', functionContext = context }
    progress:setCancelable(true)
    progress:setCaption('Reading matching photos…')

    local photos, ready, imported, importErrors, merges = {}, {}, 0, {}, {}
    for _, target in ipairs(targets) do
        if target.staged then
            if progress:isCanceled() then break end
            progress:setCaption('Importing ' .. target.key)
            local ok, err = LrTasks.pcall(try, 'import merged DNG', target.key, function()
                target.photo = importMerge(catalog, target)
            end)
            if ok then
                work.photos[#work.photos + 1] = target.photo
                merges[#merges + 1] = target.photo
                imported = imported + 1
                if imported % 5 == 0 then
                    work.emit('progress', { processed = 0, total = #targets, imported_merges = imported })
                end
            elseif target.dec then
                error(err, 0)       -- keep the decision waiting
            else                    -- nothing depends on this one: leave it staged for the next sync
                importErrors[#importErrors + 1] = tostring(err)
            end
            LrTasks.yield()
        end
        if target.photo then
            ready[#ready + 1] = target
            photos[#photos + 1] = target.photo
        end
    end
    local added = AddPhotos.register(catalog, work.additions, work.deferred, reachInbox, progress, work.emit)
    for _, photo in ipairs(added) do work.photos[#work.photos + 1] = photo end
    local inCatalog = {}
    if #work.additions > 0 then
        for _, photo in ipairs(work.photos) do inCatalog[photo] = true end
    end
    for _, entry in ipairs(work.additions) do
        for _, target in ipairs(entry.targets) do
            if target.photo then
                local photo = target.photo
                if not inCatalog[photo] then
                    work.photos[#work.photos + 1] = photo
                    inCatalog[photo] = true
                end
                ready[#ready + 1] = target
                photos[#photos + 1] = photo
                if target.ai then work.matchedAI[target.key] = true end
            end
        end
    end
    for key, row in pairs(work.aiByKey) do
        if not work.matchedAI[key] then work.waitingLines[#work.waitingLines + 1] = row.line end
    end
    targets = ready
    local total = #photos
    local fmt, props = {}, {}
    if total > 0 then
        fmt = catalog:batchGetFormattedMetadata(photos, { 'caption' })
        props = catalog:batchGetPropertyForPlugin(photos, _PLUGIN, { 'aiCaption', 'peopleSet' })
    end
    for i, photo in ipairs(photos) do
        local p = props[photo] or {}
        local target = targets[i]
        target.caption = (fmt[photo] or {}).caption or ''
        target.aiCaption = p.aiCaption
        target.peopleSet = p.peopleSet
    end

    local rejectKeywords, collectionNote = {}
    if decRows > 0 and total > 0 and not progress:isCanceled() then
        local status = catalog:withWriteAccessDo('AI Cull: reject keywords', function()
            local parent = catalog:createKeyword('Cull', {}, false, nil, true)
            for _, name in ipairs({ 'Burst reject', 'Merged source' }) do
                rejectKeywords[name] = catalog:createKeyword(name, {}, true, parent, true)
            end
        end, { timeout = 60 })
        assert(status == 'executed', 'Catalog write access unavailable for cull keywords.')
        local ok, err = LrTasks.pcall(function()
            catalog:withWriteAccessDo('AI Cull: smart collections', function()
                catalog:createSmartCollection(COLLECTION_NAME, {
                    { criteria = 'keywords', operation = 'words', value = 'Burst reject' },
                    { criteria = 'pick', operation = '==', value = -1 },
                    combine = 'intersect',
                }, nil, true)
                catalog:createSmartCollection(SOURCES_NAME, {
                    { criteria = 'keywords', operation = 'words', value = 'Merged source' },
                    combine = 'intersect',
                }, nil, true)
            end, { timeout = 60 })
        end)
        if not ok then collectionNote = 'Could not create the "' .. COLLECTION_NAME .. '" or "' .. SOURCES_NAME .. '" smart collection: ' .. tostring(err) end
    end

    -- Read People keywords before writing. Yield between groups of reads.
    local peoplePlan = {}       -- photo index -> Core.peoplePlan(...), plus .objs: the keywords to remove
    if peopleRows > 0 and not progress:isCanceled() then
        progress:setCaption('Reading People keywords…')
        local reads = 0
        for idx = 1, total do
            local s = targets[idx]
            if s.names and (#s.names > 0 or (s.peopleSet or '') ~= '') then
                local current, objs = {}, {}
                try('read keywords', s.key, function() current, objs = peopleOnPhoto(photos[idx]) end)
                local plan = Core.peoplePlan(s.names, s.peopleSet, current)
                if plan then
                    plan.objs = objs
                    peoplePlan[idx] = plan
                end
                reads = reads + 1
                if reads % PEOPLE_READ_YIELD == 0 then
                    progress:setPortionComplete(idx, total)
                    LrTasks.yield()
                    if progress:isCanceled() then break end    -- the loop below stops before writing
                end
            end
        end
        work.emit('progress', { processed = 0, total = total, changed = 0, ai_applied = 0, phone_applied = 0,
                                people_photos_changed = 0 })
    end

    -- Apply in batches. Create each keyword once: calling createKeyword
    -- repeatedly for the same name within one write transaction can hand back a stale reference
    -- that addKeyword then rejects. Keyword objects are catalog-level, so the cache is safe
    -- across batches.
    local keywordCache = {}
    local function keywordFor(kw)
        if not keywordCache[kw] then
            keywordCache[kw] = catalog:createKeyword(kw, {}, true, nil, true)
        end
        return keywordCache[kw]
    end

    -- People > name: the parent (not exported) is created with the first child, then both are cached.
    local peopleParent, personCache = nil, {}
    local function personKeyword(name)
        local lower = name:lower()
        if not personCache[lower] then
            if not peopleParent then
                peopleParent = catalog:createKeyword(Core.PEOPLE_PARENT, {}, false, nil, true)
            end
            personCache[lower] = catalog:createKeyword(name, {}, true, peopleParent, true)
        end
        return personCache[lower]
    end

    local receipt = {}
    local seenDec = {}
    local counts = { ai = 0, dec = 0, flags = 0, flagKept = 0, starsKept = 0, captionLeft = 0,
                     captionRepaired = 0, captionRepairLeft = 0,
                     peoplePhotos = 0, peopleAdded = 0, peopleRemoved = 0, changed = 0 }

    -- applyOne and applyPeople return whether they wrote anything to the photo at all. That is what
    -- `changed` in the progress and completed events counts: a run over the whole catalog reports how
    -- many photos it looked at (`total`/`processed`) and how many it actually altered (DAN-427).
    local function applyOne(photo, s)
        local ai, dec = s.ai, s.dec
        local wrote = false
        local folder, fname = s.key:match('^([^/]*)/(.*)$')
        if ai then
            counts.ai = counts.ai + 1
            for _, kw in ipairs(ai.keywords) do
                if kw ~= '' then
                    try(string.format('addKeyword(%q)', kw), s.key, function() photo:addKeyword(keywordFor(kw)) end)
                    wrote = true
                end
            end
        end

        -- A hand-set flag also protects the decision note and keywords.
        local fa, sa, flagNow, starsNow, note
        if dec then
            counts.dec = counts.dec + 1
            seenDec[dec.folder .. '/' .. dec.fname] = true
            local mineFlag, mineStars
            try('read flag and rating', s.key, function()
                flagNow = photo:getRawMetadata('pickStatus')
                starsNow = photo:getRawMetadata('rating')
                mineFlag = tonumber(photo:getPropertyForPlugin(_PLUGIN, 'cullFlag'))
                mineStars = tonumber(photo:getPropertyForPlugin(_PLUGIN, 'cullStars'))
            end)
            local fm, sm
            fa, fm = Core.decideFlag(flagNow, mineFlag, dec.pick)
            if fa == 'set' then
                try('setRawMetadata(pickStatus)', s.key, function() photo:setRawMetadata('pickStatus', dec.pick) end)
                counts.flags = counts.flags + 1
                wrote = true
            end
            if fm ~= mineFlag then
                try('setPropertyForPlugin(cullFlag)', s.key, function()
                    photo:setPropertyForPlugin(_PLUGIN, 'cullFlag', fm and tostring(fm) or nil)
                end)
                wrote = true
            end
            sa, sm = Core.decideStars(starsNow, mineStars, dec.stars)
            if sa == 'set' then
                local value = (dec.stars or 0) > 0 and dec.stars or nil
                try('setRawMetadata(rating)', s.key, function() photo:setRawMetadata('rating', value) end)
                wrote = true
            end
            if sm ~= mineStars then
                try('setPropertyForPlugin(cullStars)', s.key, function()
                    photo:setPropertyForPlugin(_PLUGIN, 'cullStars', sm and tostring(sm) or nil)
                end)
                wrote = true
            end
            if fa ~= 'kept' then
                note = Core.decisionNote(dec)
                local wanted = Core.rejectKeyword(note)
                for name, keyword in pairs(rejectKeywords) do
                    if name == wanted then
                        try('addKeyword(' .. name .. ')', s.key, function() photo:addKeyword(keyword) end)
                        wrote = true
                    elseif LrTasks.pcall(function() photo:removeKeyword(keyword) end) then
                        -- Removing an absent keyword can throw.
                        wrote = true
                    end
                end
            end
        end

        if s.repair then
            -- Read again under write access in case the caption changed during the sync.
            try('read caption for repair', s.key, function()
                s.caption = photo:getFormattedMetadata('caption') or ''
                s.aiCaption = photo:getPropertyForPlugin(_PLUGIN, 'aiCaption')
            end)
        end
        local newCap, store, status
        if s.repair and (Core.isJunkCaption(s.aiCaption)
                or s.repair.yoursJunk and Core.isMarkedYoursJunk(s.caption, s.aiCaption)) then
            local repaired, reason
            repaired, store, reason = Core.repairCaption(s.caption, s.aiCaption, s.repair.caption, s.repair.yoursJunk)
            newCap = repaired or s.caption
            if note ~= nil then newCap = Core.mergeCaption(newCap, store, nil, note, 'keep') end
            local outcome
            if repaired then
                counts.captionRepaired = counts.captionRepaired + 1
                outcome = 'caption_repaired'
            else
                counts.captionRepairLeft = counts.captionRepairLeft + 1
                outcome = 'caption_repair_left'
            end
            receipt[#receipt + 1] = Core.receiptLine(folder, fname, outcome, reason)
        elseif Core.isJunkCaption(s.aiCaption) and note == nil then
            newCap, store = s.caption, s.aiCaption
        else
            local sentence = ai and not Core.isJunkCaption(s.aiCaption) and ai.caption or nil
            newCap, store, status = Core.mergeCaption(s.caption, s.aiCaption, sentence, note, 'keep')
        end
        if newCap ~= s.caption then
            try('setRawMetadata(caption)', s.key, function() photo:setRawMetadata('caption', newCap) end)
            wrote = true
        end
        if store ~= s.aiCaption then
            try('setPropertyForPlugin(aiCaption)', s.key, function() photo:setPropertyForPlugin(_PLUGIN, 'aiCaption', store) end)
            wrote = true
        end

        if status == 'kept_edited' or status == 'kept_unknown' then
            counts.captionLeft = counts.captionLeft + 1
            receipt[#receipt + 1] = Core.receiptLine(folder, fname, 'caption_left',
                status == 'kept_edited' and 'you edited the AI sentence' or 'caption not written by this plugin')
        end
        if not dec then return wrote end
        if fa == 'kept' then
            counts.flagKept = counts.flagKept + 1
            receipt[#receipt + 1] = Core.receiptLine(dec.folder, dec.fname, 'your_flag_kept',
                flagNow == 1 and 'you picked it' or 'you rejected it', dec.version)
        else
            receipt[#receipt + 1] = Core.receiptLine(dec.folder, dec.fname, 'applied', dec.flag, dec.version)
        end
        if sa == 'kept' then
            counts.starsKept = counts.starsKept + 1
            receipt[#receipt + 1] = Core.receiptLine(dec.folder, dec.fname, 'your_stars_kept',
                tostring(starsNow) .. ' stars', dec.version)
        end
        return wrote
    end

    -- Add the names the photo lacks, remove only the ones this plugin set before, and remember the
    -- names now wanted. The plan came from Core.peoplePlan, so nothing here decides what to remove.
    local function applyPeople(photo, s, plan)
        local wrote = false
        for _, name in ipairs(plan.add) do
            try(string.format('addKeyword(People > %q)', name), s.key, function()
                photo:addKeyword(personKeyword(name))
            end)
            wrote = true
        end
        for _, name in ipairs(plan.remove) do
            try(string.format('removeKeyword(People > %q)', name), s.key, function()
                photo:removeKeyword(plan.objs[name:lower()])
            end)
            wrote = true
        end
        if plan.store ~= s.peopleSet then
            try('setPropertyForPlugin(peopleSet)', s.key, function()
                photo:setPropertyForPlugin(_PLUGIN, 'peopleSet', plan.store)
            end)
            wrote = true
        end
        counts.peoplePhotos = counts.peoplePhotos + 1
        counts.peopleAdded = counts.peopleAdded + #plan.add
        counts.peopleRemoved = counts.peopleRemoved + #plan.remove
        return wrote
    end

    local i = 1
    while i <= total do
        if progress:isCanceled() then break end
        local batchEnd = math.min(i + BATCH_SIZE - 1, total)
        local status = catalog:withWriteAccessDo('Sync with Culling Bay', function()
            for idx = i, batchEnd do
                local s = targets[idx]
                local wrote = false
                if s.ai or s.dec or s.repair then wrote = applyOne(photos[idx], s) end
                if peoplePlan[idx] then wrote = applyPeople(photos[idx], s, peoplePlan[idx]) or wrote end
                if wrote then counts.changed = counts.changed + 1 end
            end
        end, { timeout = 60 })
        assert(status == 'executed', 'Catalog write access unavailable while applying culls.')
        progress:setPortionComplete(batchEnd, total)
        progress:setCaption(string.format('%d / %d photos (%d AI, %d phone, %d people)',
            batchEnd, total, counts.ai, counts.dec, counts.peoplePhotos))
        work.emit('progress', { processed = batchEnd, total = total, changed = counts.changed,
                                ai_applied = counts.ai, phone_applied = counts.dec,
                                people_photos_changed = counts.peoplePhotos })
        LrTasks.yield()  -- only safe between batches, outside write access
        i = batchEnd + 1
    end
    local summary = string.format(
        '%d matching photo(s).\nAI data: %d row(s), applied to %d photo(s).\nPhone culls: %d row(s), '
            .. 'applied to %d photo(s); %d flag(s) set, %d of your flags kept, %d of your ratings kept.\n'
            .. 'Captions left as yours: %d.',
        total, work.aiRows, counts.ai, decRows, counts.dec, counts.flags, counts.flagKept, counts.starsKept,
        counts.captionLeft)
    if imported > 0 then
        summary = summary .. string.format('\nMerged DNGs imported: %d.', imported)
    end
    summary = summary .. string.format('\nPhotos added from the NAS: %d.', #added)
    if work.repair.path or work.repairCount + work.missingRepairs > 0 then
        summary = summary .. string.format('\n29 Nov captions: %d repaired, %d left as yours, %d without an AI sentence.',
            counts.captionRepaired, counts.captionRepairLeft, work.missingRepairs)
    end
    if work.people.path then
        summary = summary .. string.format('\nPeople: %d row(s); %d photo(s) changed, %d keyword(s) added and %d removed.',
            peopleRows, counts.peoplePhotos, counts.peopleAdded, counts.peopleRemoved)
    end
    if collectionNote then summary = summary .. '\n\n' .. collectionNote end

    if progress:isCanceled() and work.remote then
        progress:done()
        work.emit('failed', { error = string.format('Canceled in Lightroom after %d of %d photos. '
            .. 'Already-applied changes were kept; run it again to finish.', i - 1, total),
            processed = i - 1, total = total })
        return
    end
    if progress:isCanceled() then
        progress:done()
        LrDialogs.message('AI Cull Sync canceled',
            summary .. '\n\nStopped after ' .. (i - 1) .. ' photo(s). Already-applied changes were '
                .. 'kept; the input files stay in place, so re-run to finish.')
        return
    end

    -- What became of each photo asked for: added or already there, tried again when the NAS is back, or
    -- not possible, which the receipt explains.
    local addsLeft, refused, addsFailed, addFailure = {}, {}, 0, nil
    for _, entry in ipairs(work.additions) do
        for _, target in ipairs(entry.targets) do
            if work.adds.rows[target.key] then refused[target.key] = target.refused or false end
        end
    end
    for key, row in pairs(work.adds.rows) do
        local reason
        if refused[key] then
            reason = refused[key]
        elseif work.deferred[key] then
            addsLeft[key] = true
        elseif refused[key] == nil and not work.registered[LrStringUtils.lower(key)] then
            reason = Core.originalPath(M.LIBRARY, row.folder, row.fname) and 'The original is not on the NAS.'
                or 'Its folder name does not start with a year. Import it in Lightroom by hand.'
        end
        if reason then
            addsFailed, addFailure = addsFailed + 1, addFailure or (key .. ': ' .. reason)
            receipt[#receipt + 1] = Core.receiptLine(row.folder, row.fname, 'add_failed', (reason:gsub('[%c]', ' ')))
        end
        if not work.decisions.rows[key] then work.deferred[key] = nil end
    end

    -- A complete run records unmatched phone rows and keeps unmatched AI rows for later.
    local missing, retryCount, retryExample = 0, 0, nil
    for key, dec in pairs(work.decisions.rows) do
        if seenDec[key] then
            work.deferred[key] = nil
        elseif work.deferred[key] then
            retryCount = retryCount + 1
            retryExample = retryExample or (key .. ': ' .. work.deferred[key])
        else
            missing = missing + 1
            receipt[#receipt + 1] = Core.receiptLine(dec.folder, dec.fname, 'missing', 'not in the catalog', dec.version)
        end
    end
    if counts.peoplePhotos > 0 then      -- a comment line: Culling Bay's receipt reader skips these
        table.insert(receipt, 1, string.format('#people photos=%d added=%d removed=%d',
            counts.peoplePhotos, counts.peopleAdded, counts.peopleRemoved))
    end
    local notes = {}
    if #importErrors > 0 then
        notes[#notes + 1] = string.format('%d merged photo(s) could not be imported and will be tried again. %s',
            #importErrors, importErrors[1])
    end
    if addsFailed > 0 then
        notes[#notes + 1] = string.format('%d photo(s) could not be added to Lightroom. %s', addsFailed, addFailure)
    end
    if work.heldMerges > 0 then notes[#notes + 1] = heldText(work.heldMerges) end
    if retryCount > 0 then
        notes[#notes + 1] = string.format('%d phone row(s) kept for retry. %s', retryCount, retryExample)
    end
    local receiptLeaf, cok, cinfo
    if (#work.additions > 0 or retryCount > 0 or next(addsLeft)) and not AddPhotos.reachable(reachInbox) then
        notes[#notes + 1] = 'The NAS is unavailable. Catalog changes were kept and inbox files will be retried.'
    else
        local stamp = newStamp()
        local receiptOK = true
        if (work.decisions.path and (retryCount == 0 or decRows > retryCount)) or #receipt > 0 then
            local ok, info = writeReceipt(M.INBOX, stamp, receipt)
            receiptOK = ok
            if ok then receiptLeaf = LrPathUtils.leafName(info) end
            notes[#notes + 1] = ok and ('Receipt: applied/' .. LrPathUtils.leafName(info))
                or ('Could not write the receipt: ' .. tostring(info))
        end
        local waitingOK = true
        if #work.waitingLines > 0 or work.waiting.path then
            local err
            if work.waiting.invalid then
                waitingOK, err = false, 'The existing file was skipped.'
            else
                waitingOK, err = writeWaiting(work.waiting, work.waitingLines)
            end
            notes[#notes + 1] = waitingOK
                and string.format('%d AI row(s) kept in %s.', #work.waitingLines, Core.WAITING_FILE)
                or ('Could not update ' .. Core.WAITING_FILE .. ': ' .. tostring(err))
        end
        local function archive(input, deferred)
            local ok, err = moveToApplied(input, stamp, deferred)
            if not ok then
                notes[#notes + 1] = 'Could not move ' .. LrPathUtils.leafName(input.path) .. ' to applied/: ' .. tostring(err)
            end
        end
        if work.pending.path and waitingOK then archive(work.pending) end
        if work.decisions.path and receiptOK and (retryCount == 0 or decRows > retryCount) then
            archive(work.decisions, work.deferred)
        end
        if work.adds.path and receiptOK then archive(work.adds, addsLeft) end
        if work.repair.path and receiptOK then archive(work.repair) end
        if missing > 0 then
            notes[#notes + 1] = string.format('%d phone row(s) matched no catalog photo; the receipt lists them.', missing)
        end
        cok, cinfo = writeCatalog(catalog, work.photos, M.INBOX, stamp)
        notes[#notes + 1] = cok and string.format('Flags and ratings of %d photo(s) sent back to Culling Bay.', cinfo)
            or ('Could not write the catalog file for Culling Bay: ' .. tostring(cinfo))
        recordSynced(catalog, work.catalogPath, work)
    end
    AddPhotos.previews(catalog, added, merges, reachInbox, progress, work.emit, notes)
    progress:done()
    if work.remote then
        work.emit('completed', {
            quick = work.scope ~= nil,
            catalog_path = work.catalogPath, total = total, processed = i - 1, changed = counts.changed,
            ai_rows = work.aiRows, ai_applied = counts.ai,
            phone_rows = decRows, phone_applied = counts.dec, imported_merges = imported,
            photos_added = #added, phone_rows_for_retry = retryCount,
            flags_set = counts.flags, flags_kept = counts.flagKept, stars_kept = counts.starsKept,
            captions_left = counts.captionLeft, captions_repaired = counts.captionRepaired,
            captions_repair_left = counts.captionRepairLeft,
            people_rows = peopleRows, people_photos_changed = counts.peoplePhotos,
            people_added = counts.peopleAdded, people_removed = counts.peopleRemoved,
            unmatched_phone_rows = missing, waiting_ai_rows = #work.waitingLines,
            receipt = receiptLeaf, catalog_rows_sent = cok and cinfo or nil,
            summary = summary, notes = notes,
        })
        return
    end
    LrDialogs.message('AI Cull Sync complete', summary .. '\n\n' .. table.concat(notes, '\n'))
end

local function offerText(phone, adds, ai, people, repairs, merges)
    local items = {}
    if adds > 0 then items[#items + 1] = string.format('%d photo%s to add', adds, adds == 1 and '' or 's') end
    if merges > 0 then items[#items + 1] = string.format('%d new HDR or panorama merge%s', merges, merges == 1 and '' or 's') end
    if phone > 0 then items[#items + 1] = string.format('%d phone cull%s', phone, phone == 1 and '' or 's') end
    if ai > 0 then
        items[#items + 1] = string.format('AI captions and keywords for %d photo%s', ai, ai == 1 and '' or 's')
    end
    if people > 0 then items[#items + 1] = string.format('names for %d photo%s', people, people == 1 and '' or 's') end
    if repairs > 0 then
        items[#items + 1] = string.format('repairs for %d caption%s from the 29 Nov sync',
            repairs, repairs == 1 and '' or 's')
    end
    local last = table.remove(items)
    local text = last
    if #items > 0 then
        text = table.concat(items, ', ') .. (#items == 1 and ' and ' or ', and ') .. last
    end
    return 'Culling Bay has ' .. text .. ' waiting. Apply now?'
end

local function noEmit() end

local function check(context, opts)
    local interactive = not opts or opts.interactive ~= false
    local remote = opts and opts.remote
    local emit = noEmit
    local catalogPath = LrApplication.activeCatalog():getPath()
    if remote then
        emit = function(event, payload) return RemoteReport.send(remote, event, payload) end
        if remote.catalog and remote.catalog ~= catalogPath then
            emit('failed', { error = 'Lightroom has a different catalog open than the one requested.',
                catalog_path = catalogPath })
            return
        end
        emit('accepted', { catalog_path = catalogPath, version = Core.VERSION })
    end

    local ok, reachable, reason = LrTasks.pcall(reachInbox)
    if not ok or not reachable then
        local msg = (ok and reason)
            or ("Could not check the Culling Bay inbox: " .. tostring(reachable))
        emit('failed', { error = msg })
        if interactive then
            LrDialogs.message('AI Cull Sync', msg)
        end
        return
    end

    local skipped = {}
    local decisions = readInbox(Core.DECISIONS_FILE, Core.parseDecisionLine, Core.isDecisionsHeader, skipped)
    local adds = readInbox(Core.ADD_FILE, Core.parseAddLine, Core.isAddHeader, skipped)
    local pending = readInbox(Core.AI_FILE, Core.parseAILine, aiHeaderOK, skipped, true)
    local waiting = readInbox(Core.WAITING_FILE, Core.parseAILine, aiHeaderOK, skipped, true)
    local people = readInbox(Core.PEOPLE_FILE, Core.parsePeopleLine, Core.isPeopleHeader, skipped)
    local repair = readInbox(Core.REPAIR_FILE, Core.parseRepairLine, Core.isRepairHeader, skipped, true)
    local warning = #skipped > 0 and ('Skipped inbox files: ' .. table.concat(skipped, ', ') .. '.')
    local function nothingWaiting(missingRepairs, held)
        local message = 'Nothing is waiting from Culling Bay.'
        if held and held > 0 then message = heldText(held) end
        if missingRepairs and missingRepairs > 0 then
            message = message .. string.format('\n\n%d caption(s) from the 29 Nov sync have no AI sentence.', missingRepairs)
        end
        emit('nothing', { catalog_path = catalogPath, message = message, missing_repairs = missingRepairs or 0,
            photos_added = 0, skipped_inbox_files = skipped })
        if interactive then
            LrDialogs.message('AI Cull Sync', warning and (message .. '\n\n' .. warning) or message)
        end
    end
    local missingMerges = stagedMerges()
    if decisions.count + adds.count + pending.count + waiting.count + people.count == 0 and not repair.path
        and not next(missingMerges) then
        nothingWaiting()
        return
    end

    local aiByKey, aiRows = {}, 0
    for key, row in pairs(pending.rows) do aiByKey[key] = row end
    for key, row in pairs(waiting.rows) do
        if not aiByKey[key] then aiByKey[key] = row end
    end
    for _ in pairs(aiByKey) do aiRows = aiRows + 1 end

    local catalog = LrApplication.activeCatalog()
    -- The 29 Nov repairs look at every caption, so they always take a full sync.
    local synced = opts and opts.quick and Auto.enabled() and not repair.path and readSynced(catalogPath) or nil
    local scope = synced and newShoots(catalog, synced,
        { decisions = decisions, adds = adds, pending = pending, people = people, merges = missingMerges })
    local photos
    if scope then
        photos = shootPhotos(catalog, scope)
        local rows, count = {}, 0
        for key, row in pairs(people.rows) do
            if scope[row.folder] then rows[key], count = row, count + 1 end
        end
        people = { rows = rows, count = count, path = people.path, data = people.data, invalid = people.invalid }
    else
        photos = catalog:getAllPhotos()
        if #photos == 0 and decisions.count + adds.count == 0 then
            nothingWaiting()
            return
        end
    end
    local raw, captionProps = {}, {}
    if #photos > 0 then
        raw = catalog:batchGetRawMetadata(photos, { 'path', 'isVirtualCopy' })
        captionProps = catalog:batchGetPropertyForPlugin(photos, _PLUGIN, { 'aiCaption' })
    end
    local shootPaths = {}
    for _, staged in pairs(missingMerges) do shootPaths[staged.folder] = {} end
    local keysByPhoto, catalogKeys, registered = {}, {}, {}
    local masterKeys, masterByFold = {}, {}
    for _, photo in ipairs(photos) do
        local path = (raw[photo] or {}).path
        local key = Core.photoKey(path)
        if key then
            local folder = key:match('^([^/]+)/')
            keysByPhoto[photo] = key
            catalogKeys[#catalogKeys + 1] = key
            local folded = LrStringUtils.lower(key)
            registered[folded] = true
            if not raw[photo].isVirtualCopy then
                masterKeys[key] = true
                if not masterByFold[folded] then
                    masterByFold[folded] = photo
                end
            end
            local paths = shootPaths[folder]
            if paths then
                missingMerges[key] = nil
                paths[#paths + 1] = path
            end
        end
    end
    -- Plan only. Declining the offer must leave both disk and catalog untouched.
    local merges, mergeDirs, newMerges, heldMerges = {}, {}, 0, 0
    for folder, paths in pairs(shootPaths) do
        -- A same-named folder elsewhere in the catalog is not where a merge came from.
        local library = {}
        for _, path in ipairs(paths) do
            if path:sub(1, #M.LIBRARY) == M.LIBRARY then library[#library + 1] = path end
        end
        mergeDirs[folder] = Core.targetFolderPath(#library > 0 and library or paths)
    end
    for key, staged in pairs(missingMerges) do
        local dec = decisions.rows[key]
        local dir = mergeDirs[staged.folder]
        local folded = LrStringUtils.lower(key)
        if dir and not registered[folded] then
            merges[#merges + 1] = { key = key, dec = dec, staged = staged.path,
                dest = LrPathUtils.child(dir, staged.fname) }
            catalogKeys[#catalogKeys + 1] = key
            registered[folded] = true
            if not dec then newMerges = newMerges + 1 end
        elseif not dec and not registered[folded] then
            heldMerges = heldMerges + 1
        end
    end
    table.sort(merges, function(x, y) return x.key < y.key end)
    local decPhotos = phonePhotos(catalog, decisions.rows)
    local fallback = {}
    for key, dec in pairs(decisions.rows) do
        local master = masterByFold[LrStringUtils.lower(key)]
        if master and not masterKeys[key] then
            fallback[master] = fallback[master] or {}
            fallback[master][#fallback[master] + 1] = { key = key, dec = dec }
        end
    end
    local additions, deferred, canceled = AddPhotos.plan(
        context, M.LIBRARY, decisions.rows, adds.rows, registered, reachInbox, emit)
    if canceled then
        local message = 'Canceled in Lightroom while checking NAS originals.'
        emit('failed', { error = message })
        if interactive then LrDialogs.message('AI Cull Sync canceled', message) end
        return
    end

    -- Photos asked for by name were approved with that tap; only the others count towards the limit.
    local addCount, unasked = #additions, 0
    for _, entry in ipairs(additions) do
        if not entry.requested then unasked = unasked + 1 end
    end
    local limit = remote and tonumber(remote.approve)
    if not limit or limit < 1 or limit ~= math.floor(limit) or limit == math.huge then
        limit = AddPhotos.APPROVAL_THRESHOLD
    end
    if remote and unasked > limit then
        emit('approval_required', { catalog_path = catalogPath, photos_to_add = unasked,
            estimated_seconds = AddPhotos.estimate(unasked), summary = AddPhotos.offer(unasked) })
        return
    end
    for _, entry in ipairs(additions) do
        catalogKeys[#catalogKeys + 1] = entry.targets[1].key
    end
    local twins = people.count > 0 and Core.peopleTwins(people.rows, catalogKeys) or {}
    local targets, peoplePhotos, namesByPhoto, matchedAI = {}, {}, {}, {}
    local aiCount, repairCount, missingRepairs = 0, 0, 0
    for _, photo in ipairs(photos) do
        local key = keysByPhoto[photo]
        local ai = aiByKey[key]
        local dec = key and decPhotos[photo] and not raw[photo].isVirtualCopy and decisions.rows[key]
        local person = people.rows[key]
        local names = person and person.names or twins[key]
        local repairRow
        local stored = (captionProps[photo] or {}).aiCaption
        local flagged = repair.rows[key]
        if Core.isJunkCaption(stored) then
            -- A waiting AI sentence can be newer than the one-off export.
            repairRow = ai and ai.caption:find('%S') and ai or flagged
            if repairRow then repairCount = repairCount + 1 else missingRepairs = missingRepairs + 1 end
        elseif flagged and flagged.yoursJunk and stored == Core.YOURS
            and Core.isMarkedYoursJunk(photo:getFormattedMetadata('caption'), stored) then
            -- 2.3 marked this junk [yours] on 1 Dec; the PC flagged it, and the caption is still junk.
            repairRow = { caption = ai and ai.caption:find('%S') and ai.caption or flagged.caption, yoursJunk = true }
            repairCount = repairCount + 1
        end
        if ai then
            matchedAI[key] = true
            aiCount = aiCount + 1
        end
        if names then
            peoplePhotos[#peoplePhotos + 1] = photo
            namesByPhoto[photo] = names
        end
        if ai or dec or names or repairRow then
            targets[#targets + 1] = { photo = photo, key = key, ai = ai, dec = dec, names = names, repair = repairRow }
        end
        for _, alias in ipairs(fallback[photo] or {}) do
            alias.photo = photo
            alias.ai = not ai and aiByKey[alias.key] or nil
            if alias.ai then
                matchedAI[alias.key] = true
                aiCount = aiCount + 1
            end
            alias.names = not names and people.rows[alias.key] and people.rows[alias.key].names or nil
            if alias.names then
                peoplePhotos[#peoplePhotos + 1] = photo
                namesByPhoto[photo] = alias.names
            end
            targets[#targets + 1] = alias
        end
    end

    local peopleCount = peopleWaiting(catalog, peoplePhotos, namesByPhoto)
    for _, target in ipairs(merges) do
        local key = target.key
        target.ai = aiByKey[key]
        if target.ai then
            matchedAI[key] = true
            aiCount = aiCount + 1
        end
        target.names = people.rows[key] and people.rows[key].names or twins[key]
        if target.names and #target.names > 0 then peopleCount = peopleCount + 1 end
        targets[#targets + 1] = target
    end
    local addTargets = 0
    for _, entry in ipairs(additions) do
        for _, target in ipairs(entry.targets) do
            local key = target.key
            target.ai = aiByKey[key]
            if target.ai then aiCount = aiCount + 1 end
            target.names = people.rows[key] and people.rows[key].names or twins[key]
            if target.names and #target.names > 0 then peopleCount = peopleCount + 1 end
            addTargets = addTargets + 1
        end
    end
    local decCount = decisions.count
    local covered = { scope = scope, synced = synced, people = people, aiByKey = aiByKey, catalogKeys = catalogKeys }
    if decCount + adds.count + aiCount + peopleCount + repairCount + newMerges == 0 then
        recordSynced(catalog, catalogPath, covered)
        nothingWaiting(missingRepairs, heldMerges)
        return
    end
    if remote then
        local agreed = emit('ack', { catalog_path = catalogPath, total = #targets + addTargets, phone_culls = decCount,
            photos_to_add = addCount, ai_photos = aiCount,
            people_photos = peopleCount, caption_repairs = repairCount, new_merges = newMerges,
            skipped_inbox_files = skipped })
        -- An automatic run only has Lightroom while the agent says so; by now it may have given it away.
        if opts.auto and not agreed then return end
    else
        local details = warning or ''
        if addCount > 0 then
            details = AddPhotos.offer(addCount) .. (warning and '\n\n' .. warning or '')
        end
        if LrDialogs.confirm(offerText(decCount, adds.count, aiCount, peopleCount, repairCount, newMerges),
                details, 'Apply', 'Not now') ~= 'ok' then return end
    end
    apply(context, { catalog = catalog, photos = photos, heldMerges = heldMerges, targets = targets, aiRows = aiRows,
        pending = pending, waiting = waiting, waitingLines = {}, aiByKey = aiByKey, matchedAI = matchedAI,
        decisions = decisions, adds = adds, people = people, additions = additions, deferred = deferred,
        repair = repair, repairCount = repairCount, missingRepairs = missingRepairs,
        remote = remote, emit = emit, catalogPath = catalogPath,
        scope = scope, synced = synced, catalogKeys = catalogKeys, registered = registered })
end

-- For Mirror.lua: the same atomic publish and the same no-mount reachability check.
M.publishReport = publishReport
M.reachInbox = reachInbox

local checking = false
function M.checkAndOffer(context, opts)
    local interactive = not opts or opts.interactive ~= false
    local remote = opts and opts.remote
    if checking then
        if remote then
            RemoteReport.send(remote, 'busy', { error = 'A sync check is already running.' })
        elseif interactive then
            LrDialogs.message('AI Cull Sync', 'A sync check is already running.')
        end
        return
    end
    checking = true
    local ok, err = LrTasks.pcall(check, context, opts)
    checking = false
    if not ok then
        if remote then
            RemoteReport.send(remote, 'failed', { error = tostring(err) })
        else
            LrDialogs.message('AI Cull Sync error', tostring(err), 'critical')
        end
    end
end

return M
