local LrApplicationView = import 'LrApplicationView'
local LrDevelopController = import 'LrDevelopController'
local LrExportSession = import 'LrExportSession'
local LrFileUtils = import 'LrFileUtils'
local LrPathUtils = import 'LrPathUtils'
local LrSelection = import 'LrSelection'
local LrTasks = import 'LrTasks'

local M = { HEADER = '#lr-auto-request v1' }
local COLLECTION = 'Culling Bay · Lightroom Auto'

local function parse(data)
    local header, size, location, body = data:match('^([^\r\n]+)\r?\n#size=(%d+)\r?\n#remove_location=([01])\r?\n(.*)$')
    if header ~= M.HEADER then return end
    size = tonumber(size)
    if size > 65535 then return end
    local rows = {}
    for line in body:gmatch('[^\r\n]+') do
        local folder, file = line:match('^([^%c/\\]+)\t([^%c/\\]+)$')
        if not folder or #rows == 50 then return end
        rows[#rows + 1] = { line = line, key = folder .. '/' .. file }
    end
    if #rows > 0 then
        return { data = data, rows = rows, size = size, removeLocation = location == '1' }
    end
end

function M.read(inbox, skipped)
    local root = LrPathUtils.child(inbox, 'lr-auto')
    local requests, count = {}, 0
    if LrFileUtils.exists(root) ~= 'directory' then return requests, count end
    for dir in LrFileUtils.directoryEntries(root) do
        local id = LrPathUtils.leafName(dir)
        if id and #id == 32 and id:match('^[0-9a-f]+$') and LrFileUtils.exists(dir) == 'directory' then
            local path = LrPathUtils.child(dir, 'request.tsv')
            local done = LrPathUtils.child(dir, 'done.tsv')
            if LrFileUtils.exists(path) == 'file' and not LrFileUtils.exists(done) then
                local ok, data = LrTasks.pcall(LrFileUtils.readFile, path)
                local request = ok and data and parse(data)
                if request then
                    request.id, request.dir, request.path, request.done = id, dir, path, done
                    requests[#requests + 1] = request
                    count = count + #request.rows
                elseif LrFileUtils.exists(path) then
                    skipped[#skipped + 1] = 'lr-auto/' .. id .. '/request.tsv'
                end
            end
        end
    end
    return requests, count
end

local function checkSelection(catalog, photo)
    assert(catalog:getTargetPhoto() == photo and #catalog:getTargetPhotos() == 1,
        'Could not select just the Lightroom Auto photo.')
end

local function virtualCopy(catalog, photo, name)
    for _, copy in ipairs(photo:getRawMetadata('virtualCopies') or {}) do
        if copy:getFormattedMetadata('copyName') == name then return copy end
    end
    catalog:setSelectedPhotos(photo, {})
    LrTasks.yield()
    checkSelection(catalog, photo)
    local copies = catalog:createVirtualCopies(name)
    assert(copies and #copies == 1 and copies[1] ~= photo
        and copies[1]:getRawMetadata('masterPhoto') == photo, 'Could not make a virtual copy.')
    return copies[1]
end

local function exportJpeg(copy, request, stem)
    local session = LrExportSession {
        photosToExport = { copy },
        exportSettings = {
            LR_export_destinationType = 'tempFolder',
            LR_collisionHandling = 'overwrite',
            LR_renamingTokensOn = true,
            LR_tokens = request.id .. '-' .. stem,
            LR_extensionCase = 'lowercase',
            LR_format = 'JPEG',
            LR_export_colorSpace = 'sRGB',
            LR_jpeg_quality = 0.9,
            LR_jpeg_useLimitSize = false,
            LR_size_doConstrain = request.size > 0,
            LR_size_doNotEnlarge = true,
            LR_size_resizeType = 'longEdge',
            LR_size_maxHeight = request.size > 0 and request.size or nil,
            LR_size_units = 'pixels',
            LR_embeddedMetadataOption = 'all',
            LR_removeLocationMetadata = request.removeLocation,
        },
    }
    local renderedPath
    for _, rendition in session:renditions() do
        local rendered, detail = rendition:waitForRender()
        assert(rendered, detail)
        renderedPath = detail
    end
    assert(renderedPath, 'Lightroom did not render a JPEG.')
    local name = stem .. '.jpg'
    local destination = LrPathUtils.child(request.dir, name)
    local ok, err = LrTasks.pcall(function()
        assert(LrFileUtils.exists(request.path) == 'file', 'The request was removed.')
        if LrFileUtils.exists(destination) then assert(LrFileUtils.delete(destination)) end
        assert(LrFileUtils.copy(renderedPath, destination))
    end)
    LrFileUtils.delete(renderedPath)
    assert(ok, err)
    return name
end

local function finish(request, lines)
    local temp = LrFileUtils.chooseUniqueFileName(request.done .. '.tmp')
    local ok, err = LrTasks.pcall(function()
        local file = assert(io.open(temp, 'wb'))
        local written, writeError = file:write(table.concat(lines, '\n'), '\n')
        local closed, closeError = file:close()
        assert(written, writeError)
        assert(closed, closeError)
        assert(LrFileUtils.move(temp, request.done))
    end)
    if not ok then LrFileUtils.delete(temp) end
    return ok, err
end

function M.apply(catalog, requests, count, progress)
    local notes, savedView, collection = {}, nil, nil
    local prepared = false
    local exported, missing, failed = 0, 0, 0

    local function applyPhoto(request, row, index)
        local photo = row.photo
        assert(not photo:getRawMetadata('isVideo'), 'This photo is a video.')
        if not savedView then
            local active = catalog:getTargetPhoto()
            local others = {}
            if active then
                for _, selected in ipairs(catalog:getTargetPhotos()) do
                    if selected ~= active then others[#others + 1] = selected end
                end
            end
            savedView = { module = LrApplicationView.getCurrentModuleName(), active = active,
                others = others, sources = catalog:getActiveSources(), filter = catalog:getCurrentViewFilter() }
        end
        LrApplicationView.switchToModule('library')
        if not prepared then
            assert(catalog:setActiveSources(catalog.kAllPhotos), 'Could not open All Photographs.')
            LrTasks.yield()
            savedView.allFilter = catalog:getCurrentViewFilter()
            catalog:setViewFilter { columnBrowserActive = false, filtersActive = false, searchStringActive = false }
            prepared = true
        end
        local stem = string.format('%02d', index)
        local copy = virtualCopy(catalog, photo, 'Culling Bay Auto ' .. request.id .. '-' .. stem)
        local autoApplied, autoError = LrTasks.pcall(function()
            if catalog:getTargetPhoto() ~= copy then catalog:setSelectedPhotos(copy, {}) end
            LrApplicationView.switchToModule('develop')
            LrTasks.yield()
            assert(LrApplicationView.getCurrentModuleName() == 'develop', 'Could not open Develop.')
            checkSelection(catalog, copy)
            LrDevelopController.setAutoTone()
            LrTasks.yield()
        end)
        local usedCollection
        catalog:withWriteAccessDo('Collect Culling Bay Auto copy', function()
            local target = collection or assert(catalog:createCollection(COLLECTION, nil, true))
            target:addPhotos { copy }
            usedCollection = target
        end, { timeout = 60 })
        collection = assert(usedCollection, 'Could not add the copy to the collection.')
        assert(autoApplied, autoError)
        return exportJpeg(copy, request, stem)
    end

    local ok, err = LrTasks.pcall(function()
        for _, request in ipairs(requests) do
            local read, data
            if LrFileUtils.exists(request.path) == 'file' and not LrFileUtils.exists(request.done) then
                read, data = LrTasks.pcall(LrFileUtils.readFile, request.path)
            end
            if read and data == request.data then
                local lines = { '#lr-auto-done v1' }
                for index, row in ipairs(request.rows) do
                    if progress:isCanceled() or not LrFileUtils.exists(request.path) then break end
                    progress:setCaption('Lightroom Auto: ' .. row.line:gsub('\t', '/'))
                    local result = 'missing'
                    if row.photo == false then
                        result = 'failed: More than one catalog photo has this shoot folder and file name.'
                        failed = failed + 1
                    elseif not row.photo then
                        missing = missing + 1
                    else
                        local success, detail = LrTasks.pcall(applyPhoto, request, row, index)
                        if success then
                            result = detail
                            exported = exported + 1
                        else
                            result = 'failed: ' .. tostring(detail):gsub('^.-:%d+: ', ''):gsub('%c', ' ')
                            failed = failed + 1
                        end
                    end
                    lines[#lines + 1] = row.line .. '\t' .. result
                    progress:setPortionComplete(exported + missing + failed, count)
                end
                if #lines == #request.rows + 1 and LrFileUtils.exists(request.path) then
                    local finished, why = finish(request, lines)
                    if not finished then notes[#notes + 1] = 'Could not save Lightroom Auto results: ' .. tostring(why) end
                end
            end
            if progress:isCanceled() then break end
        end
    end)

    if savedView then
        local restored, why = LrTasks.pcall(function()
            LrApplicationView.switchToModule('library')
            if savedView.allFilter then catalog:setViewFilter(savedView.allFilter) end
            if #savedView.sources == 1 and type(savedView.sources[1]) == 'string' then
                catalog:setActiveSources(savedView.sources[1])
            elseif #savedView.sources > 0 then
                catalog:setActiveSources(savedView.sources)
            end
            LrTasks.yield()
            catalog:setViewFilter(savedView.filter)
            if savedView.active then
                catalog:setSelectedPhotos(savedView.active, savedView.others)
            else
                LrSelection.selectNone()
            end
            LrApplicationView.switchToModule(savedView.module)
        end)
        if not restored then notes[#notes + 1] = 'Could not restore the Lightroom view: ' .. tostring(why) end
    end
    if not ok then notes[#notes + 1] = 'Lightroom Auto stopped: ' .. tostring(err) end
    if progress:isCanceled() then notes[#notes + 1] = 'Lightroom Auto stopped. Run sync again to finish.' end
    table.insert(notes, 1, string.format('Lightroom Auto: %d JPEGs, %d missing, %d failed.', exported, missing, failed))
    return table.concat(notes, '\n')
end

return M
