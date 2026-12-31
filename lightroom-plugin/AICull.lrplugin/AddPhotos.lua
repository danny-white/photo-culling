local LrFileUtils = import 'LrFileUtils'
local LrProgressScope = import 'LrProgressScope'
local LrStringUtils = import 'LrStringUtils'
local LrTasks = import 'LrTasks'
local Core = require 'CullCore'

local M = { APPROVAL_THRESHOLD = 40 }
local SCAN_BATCH = 20
local ADD_BATCH = 5
local WRITE_TIMEOUT = 10
local THUMB_SIZE = 1024
local THUMB_TIMEOUT = 90       -- seconds for one photo
local MAX_THUMB_TIMEOUTS = 2   -- then stop asking, so a stuck renderer can't hold the sync

function M.estimate(count)
    return math.floor(count * 5.6 + 0.5)
end

function M.offer(count)
    local seconds = M.estimate(count)
    return string.format('Add %d photo(s) from the NAS and build previews (about %d min %02d sec).',
        count, math.floor(seconds / 60), seconds % 60)
end

-- Keep this separate from a file existence check. SMB can disappear during a scan,
-- and a negative file lookup on a disconnected share is not evidence of a missing original.
function M.reachable(probe)
    local ok, available = LrTasks.pcall(probe)
    return ok and available
end

-- rows: the phone's decisions; a pick, a reject or stars bring a missing photo in. requests: the photos
-- Danny asked to add, whatever their flag. A group with `requested` needs no approval.
function M.plan(context, library, rows, requests, registered, probe, emit)
    local candidates = {}
    local function candidate(key, row, dec)
        if registered[LrStringUtils.lower(key)] then return end
        local path = Core.originalPath(library, row.folder, row.fname)
        if path then
            candidates[#candidates + 1] = { key = key, dec = dec, folder = row.folder, path = path,
                requested = requests[key] ~= nil }
        end
    end
    for key, dec in pairs(rows) do
        if dec.pick ~= 0 or (dec.stars or 0) > 0 or requests[key] then candidate(key, dec, dec) end
    end
    for key, row in pairs(requests) do
        if not rows[key] then candidate(key, row) end
    end
    table.sort(candidates, function(a, b)
        local pickA, pickB = a.dec ~= nil and a.dec.pick == 1, b.dec ~= nil and b.dec.pick == 1
        if pickA ~= pickB then return pickA end
        return a.key < b.key
    end)

    local groups, byKey = {}, {}
    for _, target in ipairs(candidates) do
        local folded = LrStringUtils.lower(target.key)
        if not byKey[folded] then
            byKey[folded] = { targets = {} }
            groups[#groups + 1] = byKey[folded]
        end
        local targets = byKey[folded].targets
        targets[#targets + 1] = target
        if target.requested then byKey[folded].requested = true end
    end

    local additions, deferred = {}, {}
    if #groups == 0 then return additions, deferred, false end
    local progress = LrProgressScope { title = 'Checking NAS originals', functionContext = context }
    progress:setCancelable(true)
    local online = true
    for first = 1, #groups, SCAN_BATCH do
        if progress:isCanceled() then break end
        local last = math.min(first + SCAN_BATCH - 1, #groups)
        online = online and M.reachable(probe)
        if online then
            for i = first, last do
                local group = groups[i]
                for _, target in ipairs(group.targets) do
                    local ok, kind = LrTasks.pcall(LrFileUtils.exists, target.path)
                    if ok and kind == 'file' then
                        group.path = target.path
                        break
                    end
                    if not ok then group.unreadable = true end
                end
            end
            online = M.reachable(probe)
        end
        for i = first, last do
            local group = groups[i]
            if online and group.path then
                additions[#additions + 1] = group
            elseif not online or group.unreadable then
                for _, target in ipairs(group.targets) do
                    deferred[target.key] = 'The NAS original could not be checked.'
                end
            end
        end
        progress:setPortionComplete(last, #groups)
        if last < #groups then
            emit('progress', { phase = 'planning', originals_checked = last, originals_total = #groups })
        end
        LrTasks.yield()
    end
    local canceled = progress:isCanceled()
    progress:done()
    return additions, deferred, canceled
end

-- Recheck inside the write gate, including folders on other volumes. A manual import
-- or a different plug-in may have registered the photo since the plan was made.
local function findRegistered(catalog, wanted)
    local found = {}
    local function walk(folder)
        if wanted[LrStringUtils.lower(folder:getName())] then
            for _, photo in ipairs(folder:getPhotos(false)) do
                local key = Core.photoKey(photo:getRawMetadata('path'))
                if key then
                    key = LrStringUtils.lower(key)
                    if not found[key] or not photo:getRawMetadata('isVirtualCopy') then found[key] = photo end
                end
            end
        end
        for _, child in ipairs(folder:getChildren()) do walk(child) end
    end
    for _, folder in ipairs(catalog:getFolders()) do walk(folder) end
    return found
end

function M.register(catalog, additions, deferred, probe, progress, emit)
    local added = {}
    local online = true
    for first = 1, #additions, ADD_BATCH do
        if progress:isCanceled() then break end
        local last = math.min(first + ADD_BATCH - 1, #additions)
        progress:setCaption(string.format('Adding NAS photos %d–%d of %d…', first, last, #additions))
        online = online and M.reachable(probe)
        local results = {}
        local ok, status
        if online then
            ok, status = LrTasks.pcall(function()
                return catalog:withWriteAccessDo('AI Cull: add NAS photos', function()
                    local wanted = {}
                    for i = first, last do
                        wanted[LrStringUtils.lower(additions[i].targets[1].folder)] = true
                    end
                    local registered = findRegistered(catalog, wanted)
                    for i = first, last do
                        local entry = additions[i]
                        local existing = registered[LrStringUtils.lower(entry.targets[1].key)]
                        if existing and existing:getRawMetadata('isVirtualCopy') then
                            results[i] = { err = 'The catalog master could not be located.' }
                        elseif existing then
                            results[i] = { photo = existing }
                        else
                            local success, photo = LrTasks.pcall(catalog.addPhoto, catalog, entry.path)
                            results[i] = success and photo and { photo = photo, added = true }
                                or { err = success and 'Lightroom returned no photo.' or tostring(photo) }
                        end
                    end
                end, { timeout = WRITE_TIMEOUT })
            end)
        end
        for i = first, last do
            local entry = additions[i]
            local result = ok and status == 'executed' and results[i]
            if result and result.added then added[#added + 1] = result.photo end
            for _, target in ipairs(entry.targets) do
                if result and result.photo then
                    target.photo = result.photo
                    deferred[target.key] = nil
                else
                    target.refused = result and result.err or nil     -- Lightroom's answer, not the NAS's
                    deferred[target.key] = not online and 'The NAS became unavailable.'
                        or (result and result.err) or ('Catalog write access failed: ' .. tostring(status))
                end
            end
        end
        progress:setPortionComplete(last, #additions)
        emit('progress', { phase = 'adding', additions_processed = last, additions_total = #additions,
            photos_added = #added })
        LrTasks.yield()
    end
    return added
end

local function hasSmartPreview(photo)
    local ok, info = LrTasks.pcall(photo.getRawMetadata, photo, 'smartPreviewInfo')
    -- Lightroom can return an empty table when a Smart Preview has not been built.
    if ok then return type(info) == 'table' and next(info) ~= nil end
end

-- As in HomelabPublish's ImportEngine, try outside write access first, retry inside
-- if the SDK requests it, and read back the preview when the metadata is available.
local function buildSmart(catalog, photo)
    if hasSmartPreview(photo) then return end
    if type(photo.buildSmartPreview) ~= 'function' then return 'Smart Preview building is unavailable.' end
    local ok, result = LrTasks.pcall(photo.buildSmartPreview, photo)
    if not ok and tostring(result):lower():find('write access', 1, true) then
        local status = catalog:withWriteAccessDo('AI Cull: build Smart Preview', function()
            ok, result = LrTasks.pcall(photo.buildSmartPreview, photo)
        end, { timeout = WRITE_TIMEOUT })
        if status ~= 'executed' then return 'Catalog write access unavailable: ' .. tostring(status) end
    end
    if not ok or result == 'failed' then return tostring(result) end
    local confirmed = hasSmartPreview(photo)
    if confirmed == false then return 'Lightroom did not record a Smart Preview.' end
    if confirmed == nil then return nil, true end
end

-- The SDK can't build a standard preview directly. Asking for a thumbnail this large makes
-- Lightroom render and keep the whole standard-size preview (checked in its preview store).
-- Returns ok, error, timedOut. A cancel returns nothing.
local function requestStandard(photo, progress)
    if type(photo.requestJpegThumbnail) ~= 'function' then return false, 'Thumbnail requests are unavailable.' end
    local done, data, reason, waited = false, nil, nil, 0
    local request = photo:requestJpegThumbnail(THUMB_SIZE, THUMB_SIZE, function(jpeg, why)
        done, data, reason = true, jpeg, why
    end)
    while not done and waited < THUMB_TIMEOUT do
        if progress:isCanceled() then return end
        LrTasks.sleep(0.25)
        waited = waited + 0.25
    end
    local _ = request   -- Lightroom drops the request if this is collected before the callback
    if not done then return false, string.format('Lightroom took over %d seconds.', THUMB_TIMEOUT), true end
    if not data or #data == 0 then return false, tostring(reason or 'Lightroom returned no image.') end
    return true
end

-- Photos added from the NAS get a Smart Preview. Those and the imported merges also get a
-- standard preview, except rejects.
function M.previews(catalog, added, merges, probe, progress, emit, notes)
    local jobs, smartLeft, standardLeft = {}, #added, 0
    local function queue(photos, smart)
        for _, photo in ipairs(photos) do
            local ok, flag = LrTasks.pcall(photo.getRawMetadata, photo, 'pickStatus')
            local standard = not (ok and flag == -1)
            if standard then standardLeft = standardLeft + 1 end
            if smart or standard then jobs[#jobs + 1] = { photo = photo, smart = smart, standard = standard } end
        end
    end
    queue(added, true)
    queue(merges, false)
    if #jobs == 0 then return end

    local failures, firstError, unconfirmed, processed = 0, nil, 0, 0
    local standardFailures, firstStandardError, timeouts = 0, nil, 0
    for i, job in ipairs(jobs) do
        if progress:isCanceled() then break end
        if (i - 1) % ADD_BATCH == 0 and not M.reachable(probe) then
            notes[#notes + 1] = 'The NAS became unavailable while building previews.'
            break
        end
        progress:setCaption(string.format('Building previews %d of %d…', i, #jobs))
        emit('progress', { phase = 'previews', previews_processed = processed, previews_total = #jobs })
        if job.smart then
            local ok, err, unknown = LrTasks.pcall(buildSmart, catalog, job.photo)
            if not ok or err then
                failures = failures + 1
                firstError = firstError or tostring(err)
            elseif unknown then
                unconfirmed = unconfirmed + 1
            end
            smartLeft = smartLeft - 1
        end
        if job.standard and timeouts < MAX_THUMB_TIMEOUTS and not progress:isCanceled() then
            local ok, built, err, timedOut = LrTasks.pcall(requestStandard, job.photo, progress)
            if not ok then built, err = false, built end
            if built == false then
                standardFailures = standardFailures + 1
                firstStandardError = firstStandardError or tostring(err)
                if timedOut then timeouts = timeouts + 1 end
            end
            if built ~= nil then standardLeft = standardLeft - 1 end
        end
        processed = i
        progress:setPortionComplete(i, #jobs)
        LrTasks.yield()
    end
    if failures > 0 then
        notes[#notes + 1] = string.format('%d Smart Preview(s) failed. %s', failures, firstError)
    end
    if unconfirmed > 0 then
        notes[#notes + 1] = string.format('%d Smart Preview build(s) could not be checked.', unconfirmed)
    end
    if smartLeft > 0 then
        notes[#notes + 1] = string.format('%d Smart Preview(s) were skipped.', smartLeft)
    end
    if standardFailures > 0 then
        notes[#notes + 1] = string.format('%d standard preview(s) failed. %s', standardFailures, firstStandardError)
    end
    if standardLeft > 0 then
        notes[#notes + 1] = string.format('%d standard preview(s) were skipped.', standardLeft)
    end
    emit('progress', { phase = 'previews', previews_processed = processed, previews_total = #jobs })
end

return M
