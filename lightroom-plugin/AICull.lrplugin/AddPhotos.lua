local LrFileUtils = import 'LrFileUtils'
local LrProgressScope = import 'LrProgressScope'
local LrStringUtils = import 'LrStringUtils'
local LrTasks = import 'LrTasks'
local Core = require 'CullCore'

local M = { APPROVAL_THRESHOLD = 40 }
local SCAN_BATCH = 20
local ADD_BATCH = 5
local WRITE_TIMEOUT = 10

function M.estimate(count)
    return math.floor(count * 5.6 + 0.5)
end

function M.offer(count)
    local seconds = M.estimate(count)
    return string.format('Add %d photo(s) from the NAS and build Smart Previews (about %d min %02d sec).',
        count, math.floor(seconds / 60), seconds % 60)
end

-- Keep this separate from a file existence check. SMB can disappear during a scan,
-- and a negative file lookup on a disconnected share is not evidence of a missing original.
function M.reachable(probe)
    local ok, available = LrTasks.pcall(probe)
    return ok and available
end

function M.plan(context, library, rows, registered, probe, emit)
    local candidates = {}
    for key, dec in pairs(rows) do
        if not registered[LrStringUtils.lower(key)] and (dec.pick ~= 0 or (dec.stars or 0) > 0) then
            local path = Core.originalPath(library, dec.folder, dec.fname)
            if path then
                candidates[#candidates + 1] = { key = key, dec = dec, path = path }
            end
        end
    end
    table.sort(candidates, function(a, b)
        local pickA, pickB = a.dec.pick == 1, b.dec.pick == 1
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
                        wanted[LrStringUtils.lower(additions[i].targets[1].dec.folder)] = true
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

function M.previews(catalog, added, probe, progress, emit, notes)
    local failures, firstError, unconfirmed, processed = 0, nil, 0, 0
    for i, photo in ipairs(added) do
        if progress:isCanceled() then break end
        if (i - 1) % ADD_BATCH == 0 and not M.reachable(probe) then
            notes[#notes + 1] = 'The NAS became unavailable while building Smart Previews.'
            break
        end
        progress:setCaption(string.format('Building Smart Preview %d of %d…', i, #added))
        emit('progress', { phase = 'previews', previews_processed = processed, previews_total = #added })
        local ok, err, unknown = LrTasks.pcall(buildSmart, catalog, photo)
        if not ok or err then
            failures = failures + 1
            firstError = firstError or tostring(err)
        elseif unknown then
            unconfirmed = unconfirmed + 1
        end
        processed = i
        progress:setPortionComplete(i, #added)
        LrTasks.yield()
    end
    if failures > 0 then
        notes[#notes + 1] = string.format('%d Smart Preview(s) failed. %s', failures, firstError)
    end
    if unconfirmed > 0 then
        notes[#notes + 1] = string.format('%d Smart Preview build(s) could not be checked.', unconfirmed)
    end
    if processed < #added then
        notes[#notes + 1] = string.format('%d Smart Preview(s) were skipped.', #added - processed)
    end
    if #added > 0 then
        emit('progress', { phase = 'previews', previews_processed = processed, previews_total = #added })
    end
end

return M
