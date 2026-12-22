--[[
  Keeps the regular "Picked" collection (the one Adobe sync carries to Lightroom on the phone) equal
  to the "Smart Picked" smart collection, which smart collections cannot do themselves because
  Adobe sync only takes regular collections. DAN-427; replaces copying by hand.

  What it does, and nothing else:
    * adds photos that are in Smart Picked to Picked, and takes photos that left Smart Picked out of
      Picked (collection membership only: removePhotos never touches the catalog, the RAW or the
      cloud asset beyond leaving that album);
    * never creates, renames or deletes a collection, never changes a flag, rating or edit;
    * does nothing when either collection is missing, ambiguous, or the wrong kind, or when the
      source looks empty or the removal looks wrong (a guard for a catalog still loading or a
      changed rule), and says why;
    * is safe to repeat: a run that finds the two equal writes nothing.
  After a run it leaves lr-index.tsv in the inbox (when Passport is reachable) so Culling Bay can say
  where each photo stands. It never mounts anything.
]]

local LrApplication = import 'LrApplication'
local LrDate        = import 'LrDate'
local LrDialogs     = import 'LrDialogs'
local LrLogger      = import 'LrLogger'
local LrPathUtils   = import 'LrPathUtils'
local LrPrefs       = import 'LrPrefs'
local LrTasks       = import 'LrTasks'

local logger = LrLogger('AICull')
logger:enable('logfile')

local M = {}
M.SOURCE = 'Smart Picked'
M.TARGET = 'Picked'
M.INDEX_FILE = 'lr-index.tsv'
M.INDEX_HEADER = '#lr-index v1'
M.DEFAULT_INTERVAL = 300
M.MIN_INTERVAL = 60
M.GUARD_MIN = 25            -- removals above this and above GUARD_FRACTION of Picked wait for a person
M.GUARD_FRACTION = 0.25
local COCOA_TO_UNIX = 978307200

-- Collections ---------------------------------------------------------------------------------

-- The one collection called `name`, searching every set. nil, reason when there are none or several.
function M.findCollection(catalog, name)
    local found = {}
    local function walk(parent)
        for _, c in ipairs(parent:getChildCollections()) do
            if c:getName() == name then found[#found + 1] = c end
        end
        for _, set in ipairs(parent:getChildCollectionSets()) do walk(set) end
    end
    walk(catalog)
    if #found == 0 then return nil, 'no collection named "' .. name .. '"' end
    if #found > 1 then return nil, string.format('%d collections are named "%s"', #found, name) end
    return found[1]
end

local function ids(photos)
    local set, n = {}, 0
    for _, photo in ipairs(photos) do
        local id = photo.localIdentifier
        if not set[id] then set[id], n = photo, n + 1 end
    end
    return set, n
end

-- What would make Picked equal to Smart Picked: { add = {photos}, remove = {photos} }.
-- Pure, so a test can pin it.
function M.plan(source, target)
    local want, wantN = ids(source)
    local have, haveN = ids(target)
    local plan = { add = {}, remove = {}, sourceCount = wantN, targetCount = haveN }
    local used = {}
    for _, photo in ipairs(source) do
        local id = photo.localIdentifier
        if have[id] == nil and not used[id] then used[id] = true; plan.add[#plan.add + 1] = photo end
    end
    used = {}
    for _, photo in ipairs(target) do
        local id = photo.localIdentifier
        if want[id] == nil and not used[id] then used[id] = true; plan.remove[#plan.remove + 1] = photo end
    end
    return plan
end

-- Whether a removal this size should wait for a person. Returns nil or the reason.
function M.removalGuard(plan)
    if plan.sourceCount == 0 and plan.targetCount > 0 then
        return string.format('%s is empty while %s holds %d photos', M.SOURCE, M.TARGET, plan.targetCount)
    end
    local n = #plan.remove
    if n > M.GUARD_MIN and n > M.GUARD_FRACTION * plan.targetCount then
        return string.format('%d of %d photos would leave %s', n, plan.targetCount, M.TARGET)
    end
end

-- One reconcile. opts.interactive: a person asked (a guard asks them instead of skipping).
-- opts.approveRemovals: a person approved, elsewhere, taking out at most this many held photos.
-- Returns { ok, added, removed, held, skippedRemoval, error }. Never raises.
function M.reconcile(catalog, opts)
    opts = opts or {}
    local result = { ok = false, added = 0, removed = 0 }
    local ok, err = LrTasks.pcall(function()
        local source, why = M.findCollection(catalog, M.SOURCE)
        if not source then error(why, 0) end
        local target, why2 = M.findCollection(catalog, M.TARGET)
        if not target then error(why2, 0) end
        if not source:isSmartCollection() then error(M.SOURCE .. ' is not a smart collection', 0) end
        if target:isSmartCollection() then error(M.TARGET .. ' is a smart collection; it has to be a regular one', 0) end

        local plan = M.plan(source:getPhotos(), target:getPhotos())
        local guard = M.removalGuard(plan)
        if guard and opts.interactive then
            local answer = LrDialogs.confirm('Mirror Picked',
                guard .. '. Take them out of ' .. M.TARGET .. ' anyway? The photos stay in the catalog; only '
                .. 'this album changes, and they leave Lightroom on the phone.', 'Take out', 'Leave them')
            if answer == 'ok' then guard = nil end
        end
        -- A remote approval covers the number the person saw, never more, and never an empty source.
        if guard and plan.sourceCount > 0 and #plan.remove <= (opts.approveRemovals or 0) then guard = nil end
        if guard then
            result.skippedRemoval = guard
            result.held = plan.sourceCount > 0 and #plan.remove or 0
            plan.remove = {}
        end
        result.added, result.removed = #plan.add, #plan.remove
        if #plan.add > 0 or #plan.remove > 0 then
            local function write()
                if #plan.add > 0 then target:addPhotos(plan.add) end
                if #plan.remove > 0 then target:removePhotos(plan.remove) end
            end
            -- Automatic runs must not wait on the user's own edit: give up after a few seconds.
            local state = catalog:withWriteAccessDo('Mirror Smart Picked to Picked', write,
                opts.interactive and nil or { timeout = 10, callback = function() end })
            if state == 'queued' then
                result.added, result.removed, result.queued = 0, 0, true
            end
        end
        result.source, result.target = source, target
    end)
    if not ok then
        result.error = tostring(err)
        logger:warn('mirror: ' .. result.error)
        return result
    end
    result.ok = true
    return result
end

-- The index for Culling Bay -----------------------------------------------------------------------

-- Every photo that is in Smart Picked or Picked (virtual copies included), one row each:
--   folder \t file \t capture \t pick \t rating \t virtual \t copyName \t <inSmart><inPicked>
function M.indexLines(catalog, source, target, summary)
    local smart = ids(source:getPhotos())
    local picked = ids(target:getPhotos())
    local photos, seen = {}, {}
    for _, set in ipairs({ smart, picked }) do
        for id, photo in pairs(set) do
            if not seen[id] then seen[id] = true; photos[#photos + 1] = photo end
        end
    end
    local raw = catalog:batchGetRawMetadata(photos, { 'path', 'isVirtualCopy', 'pickStatus', 'rating', 'captureTime' })
    -- copyName is a formatted key: as a raw key Lightroom fails with 'Unknown key: "copyName"'.
    local fmt = catalog:batchGetFormattedMetadata(photos, { 'copyName' })
    local lines = {
        M.INDEX_HEADER,
        '#generated\t' .. string.format('%d', LrDate.currentTime() + COCOA_TO_UNIX),
        '#mirror\t' .. summary,
    }
    local rows = {}
    for _, photo in ipairs(photos) do
        local r = raw[photo] or {}
        local copyName = (fmt[photo] or {}).copyName
        local folder, file = (r.path or ''):match('([^/\\]+)[/\\]([^/\\]+)$')
        if folder then
            local id = photo.localIdentifier
            local capture = r.captureTime and LrDate.timeToUserFormat(r.captureTime, '%Y-%m-%dT%H:%M:%S', false) or ''
            rows[#rows + 1] = table.concat({
                folder, file, capture, tostring(r.pickStatus or 0), tostring(r.rating or 0),
                r.isVirtualCopy and '1' or '0', (tostring(copyName or '')):gsub('[\t\r\n]', ' '),
                (smart[id] and '1' or '0') .. (picked[id] and '1' or '0'),
            }, '\t')
        end
    end
    table.sort(rows)
    for _, row in ipairs(rows) do lines[#lines + 1] = row end
    return table.concat(lines, '\n') .. '\n', #rows
end

-- Writes lr-index.tsv when Passport is reachable. Never mounts; false, reason otherwise.
function M.writeIndex(Sync, catalog, result)
    local ok, err = LrTasks.pcall(function()
        local reachable, why = Sync.reachInbox()
        if not reachable then error(why, 0) end
        local summary = string.format('%d+ %d-%s', result.added, result.removed,
            result.skippedRemoval and (' held:' .. result.skippedRemoval:gsub('[\t\r\n]', ' ')) or '')
        local text = M.indexLines(catalog, result.source, result.target, summary)
        Sync.publishReport(LrPathUtils.child(Sync.INBOX, M.INDEX_FILE), text)
    end)
    if not ok then return false, tostring(err) end
    return true
end

function M.summary(result)
    if not result.ok then return 'Could not mirror: ' .. tostring(result.error) end
    if result.queued then return 'Lightroom was busy, nothing changed. Try again.' end
    local text
    if result.added == 0 and result.removed == 0 then
        text = M.TARGET .. ' already matches ' .. M.SOURCE .. '.'
    else
        text = string.format('%s: %d added, %d removed.', M.TARGET, result.added, result.removed)
    end
    if result.skippedRemoval then
        text = text .. ' Removals held back: ' .. result.skippedRemoval .. '. Run Mirror Picked now to review.'
    end
    return text
end

-- One run for a menu item or the loop: reconcile, then the index. Returns result, indexOK, indexWhy.
function M.run(Sync, opts)
    local catalog = LrApplication.activeCatalog()
    local result = M.reconcile(catalog, opts)
    local indexed, why = false, 'not run'
    if result.ok then indexed, why = M.writeIndex(Sync, catalog, result) end
    local prefs = LrPrefs.prefsForPlugin()
    prefs.mirrorLast = string.format('%s %s%s', tostring(LrDate.currentTime()), M.summary(result),
        indexed and '' or (' (index not written: ' .. tostring(why) .. ')'))
    return result, indexed, why
end

-- The optional periodic task ----------------------------------------------------------------------

function M.interval()
    local n = tonumber(LrPrefs.prefsForPlugin().mirrorInterval)
    if n and n >= M.MIN_INTERVAL then return n end
    return M.DEFAULT_INTERVAL
end

-- Starts the loop when the setting is on. Returns at once; the loop is its own async task and the
-- newest loop wins, so a plug-in reload or a toggle never leaves two running.
function M.startLoop(Sync)
    local prefs = LrPrefs.prefsForPlugin()
    if not prefs.mirrorAuto then return false end
    local id = tostring(LrDate.currentTime()) .. '-' .. tostring(math.random(1, 1e9))
    prefs.mirrorLoop = id
    LrTasks.startAsyncTask(function()
        local first = true
        while prefs.mirrorAuto and prefs.mirrorLoop == id do
            -- Wait first: Lightroom is still opening when the plug-in loads.
            local waited, total = 0, first and 60 or M.interval()
            first = false
            while waited < total and prefs.mirrorAuto and prefs.mirrorLoop == id do
                LrTasks.sleep(5)
                waited = waited + 5
            end
            if prefs.mirrorAuto and prefs.mirrorLoop == id then
                local ok, err = LrTasks.pcall(M.run, Sync, { interactive = false })
                if not ok then logger:error('mirror loop: ' .. tostring(err)) end
            end
        end
    end)
    return true
end

return M
