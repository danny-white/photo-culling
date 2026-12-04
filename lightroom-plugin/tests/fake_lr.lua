--[[
  A small fake of the Lightroom SDK, enough to run SyncAICull.lua under plain Lua 5.1. It is
  strict where Lightroom is strict (catalog writes only inside withWriteAccessDo, no nesting, no
  yield while writing), so a script that passes here at least uses the SDK in the right order.
  It cannot prove Lightroom's own behaviour; the scratch-catalog checklist does that.
]]
local F = {}

local inWrite = false
F.writes = 0           -- catalog changes made so far, so a test can tell "wrote nothing" from "wrote the same"
F.keywordReads = 0     -- photos whose keywords were read
F.exports, F.autoCalls = {}, {}
local function needWrite(what)
    if not inWrite then error(what .. ' called outside withWriteAccessDo', 2) end
    F.writes = F.writes + 1
end

-- the plugin's hidden fields, read from the plugin itself so the fake accepts exactly those
local declared = {}
do
    local chunk = assert(loadfile('lightroom-plugin/AICull.lrplugin/AICullMetadata.lua'),
        'fake: run from the repo root')
    for _, field in ipairs(chunk().metadataFieldsForPhotos) do declared[field.id] = field end
end
F.declaredFields = declared

-- keywords ---------------------------------------------------------------------------------
-- An LrKeyword: getName() is the keyword's own name, getParent() the keyword above it (nil at the
-- top). `full` ("People > Alex") is the fake's own handle, and what Photo.keywords is keyed by.
-- Lightroom keeps one keyword per name under a parent and ignores case when it looks one up.
local Keyword = {}
Keyword.__index = Keyword
function Keyword:getName() return self.leaf end
function Keyword:getParent() return self.parent end

local registry = {}      -- lower-case full name -> keyword
local function makeKeyword(name, include, parent)
    local full = (parent and parent.full .. ' > ' or '') .. name
    local kw = registry[full:lower()]
    if not kw then
        kw = setmetatable({ full = full, leaf = name, parent = parent, includeOnExport = include }, Keyword)
        registry[full:lower()] = kw
    end
    return kw
end
-- Keywords that exist before the sync, outside any write access: "People > Pat" is Pat under People.
local function keywordByPath(full)
    local parent
    for part in full:gmatch('[^>]+') do
        part = part:match('^%s*(.-)%s*$')
        parent = makeKeyword(part, true, parent)
    end
    return parent
end

-- photos -----------------------------------------------------------------------------------
local Photo = {}
Photo.__index = Photo

-- t.keywords: the keywords the photo has before the sync, as full names ("Family", "People > Pat").
function F.photo(path, t)
    t = t or {}
    local photo = setmetatable({
        path = path, virtual = t.virtual or false, video = t.video or false,
        develop = t.develop or {}, copies = {}, master = t.master, copyName = t.copyName,
        caption = t.caption or '', pickStatus = t.pickStatus or 0, rating = t.rating,
        label = '', keywords = {}, kwObjs = {}, props = {},
    }, Photo)
    for _, full in ipairs(t.keywords or {}) do
        local kw = keywordByPath(full)
        photo.keywords[kw.full], photo.kwObjs[kw.full] = true, kw
    end
    return photo
end

function Photo:getRawMetadata(k)
    if k == 'path' then return self.path end
    if k == 'pickStatus' then return self.pickStatus end
    if k == 'rating' then return self.rating end
    if k == 'isVirtualCopy' then return self.virtual end
    if k == 'isVideo' then return self.video end
    if k == 'virtualCopies' then return self.copies end
    if k == 'masterPhoto' then return self.master end
    if k == 'keywords' then       -- an array of LrKeyword, only those on the photo itself
        F.keywordReads = F.keywordReads + 1
        local list = {}
        for _, kw in pairs(self.kwObjs) do list[#list + 1] = kw end
        table.sort(list, function(a, b) return a.full < b.full end)
        return list
    end
    error('fake: unknown raw key ' .. k)
end
function Photo:getFormattedMetadata(k)
    if k == 'caption' then return self.caption end
    if k == 'fileName' then return self.path:match('([^/]+)$') end
    if k == 'copyName' then return self.copyName end
    error('fake: unknown formatted key ' .. k)
end
function Photo:setRawMetadata(k, v)
    needWrite('setRawMetadata')
    if k == 'caption' then self.caption = v
    elseif k == 'label' then self.label = v
    elseif k == 'pickStatus' then
        assert(v == 1 or v == 0 or v == -1, 'bad pickStatus')
        self.pickStatus = v
    elseif k == 'rating' then
        assert(v == nil or (type(v) == 'number' and v >= 0 and v <= 5), 'bad rating')
        self.rating = v
    else error('fake: setRawMetadata ' .. k) end
end
function Photo:getPropertyForPlugin(plugin, f) assert(plugin == _PLUGIN); return self.props[f] end
function Photo:setPropertyForPlugin(plugin, f, v)
    needWrite('setPropertyForPlugin')
    assert(plugin == _PLUGIN)
    assert(declared[f], 'undeclared field ' .. tostring(f))
    assert(v == nil or type(v) == 'string', 'plugin fields are strings')
    self.props[f] = v
end
function Photo:addKeyword(kw)
    needWrite('addKeyword')
    assert(getmetatable(kw) == Keyword, 'fake: addKeyword wants an LrKeyword')
    self.keywords[kw.full], self.kwObjs[kw.full] = true, kw
end
function Photo:removeKeyword(kw)
    needWrite('removeKeyword')
    assert(getmetatable(kw) == Keyword, 'fake: removeKeyword wants an LrKeyword')
    if not self.keywords[kw.full] then error('fake: keyword not on photo') end  -- be strict
    self.keywords[kw.full], self.kwObjs[kw.full] = nil, nil
end

-- folders ----------------------------------------------------------------------------------
local Folder = {}
Folder.__index = Folder
function F.folder(name, children, photos)
    return setmetatable({ name = name, children = children or {}, photos = photos or {} }, Folder)
end
function Folder:getName() return self.name end
function Folder:getChildren() return self.children end
function Folder:getPhotos(includeChildren) assert(includeChildren == false, 'fake: only direct photos'); return self.photos end

-- catalog ----------------------------------------------------------------------------------
local catalog = { photos = {}, keywords = {}, collections = {}, kAllPhotos = 'all',
                  selection = {}, sources = { 'all' }, filter = {} }
function catalog:getAllPhotos() return self.photos end
function catalog:getTargetPhoto() return self.selection[1] end
function catalog:getTargetPhotos() return self.selection[1] and self.selection or self.photos end
function catalog:setSelectedPhotos(active, others)
    if F.blockSelection and F.blockSelection(active) then return end
    self.selection = { active }
    for _, photo in ipairs(others) do self.selection[#self.selection + 1] = photo end
end
function catalog:getActiveSources() return self.sources end
function catalog:setActiveSources(sources)
    self.sources = type(sources) == 'string' and { sources } or sources
    return true
end
function catalog:getCurrentViewFilter() return self.filter end
function catalog:setViewFilter(filter) self.filter = filter end
function catalog:createVirtualCopies(name)
    assert(not inWrite, 'createVirtualCopies inside write access')
    local copies = {}
    for _, photo in ipairs(self.selection) do
        local develop = {}
        for key, value in pairs(photo.develop) do develop[key] = value end
        local copy = F.photo(photo.path, { virtual = true, master = photo, copyName = name, develop = develop })
        photo.copies[#photo.copies + 1] = copy
        self.photos[#self.photos + 1] = copy
        copies[#copies + 1] = copy
        F.writes = F.writes + 1
    end
    self.selection = copies
    return copies
end
function catalog:getFolders()
    if self.folders then return self.folders end
    local byName, folders = {}, {}
    for _, photo in ipairs(self.photos) do
        local name = photo.path:match('([^/]+)/[^/]+$')
        if name then
            if not byName[name] then
                byName[name] = F.folder(name)
                folders[#folders + 1] = byName[name]
            end
            local photos = byName[name].photos
            photos[#photos + 1] = photo
        end
    end
    return folders
end
function catalog:batchGetRawMetadata(photos, keys)
    local out = {}
    for _, p in ipairs(photos) do
        local r = {}
        for _, k in ipairs(keys) do r[k] = p:getRawMetadata(k) end
        out[p] = r
    end
    return out
end
function catalog:batchGetFormattedMetadata(photos, keys)
    local out = {}
    for _, p in ipairs(photos) do
        local r = {}
        for _, k in ipairs(keys) do r[k] = p:getFormattedMetadata(k) end
        out[p] = r
    end
    return out
end
function catalog:batchGetPropertyForPlugin(photos, plugin, fields)
    local out = {}
    for _, p in ipairs(photos) do
        local r = {}
        for _, f in ipairs(fields) do r[f] = p:getPropertyForPlugin(plugin, f) end
        out[p] = r
    end
    return out
end
function catalog:withWriteAccessDo(name, fn)
    if inWrite then error('nested withWriteAccessDo') end
    inWrite = true
    local ok, err = pcall(fn)
    inWrite = false
    if not ok then error(err, 0) end
end
function catalog:createKeyword(name, syn, include, parent, returnExisting)
    needWrite('createKeyword')
    assert(parent == nil or getmetatable(parent) == Keyword, 'fake: createKeyword wants an LrKeyword parent')
    local kw = makeKeyword(name, include, parent)
    self.keywords[kw.full] = kw
    return kw
end
function catalog:createSmartCollection(name, desc, parent, canReturnPrior)
    needWrite('createSmartCollection')
    self.collections[name] = self.collections[name] or desc
    return self.collections[name]
end
function catalog:createCollection(name, parent, canReturnPrior)
    needWrite('createCollection')
    assert(not parent and canReturnPrior)
    if not self.collections[name] then
        self.collections[name] = { photos = {}, addPhotos = function(collection, photos)
            needWrite('addPhotos')
            for _, photo in ipairs(photos) do collection.photos[photo] = true end
        end }
    end
    return self.collections[name]
end
F.catalog = catalog

-- the rest of the SDK ----------------------------------------------------------------------
F.dialog = { answers = {}, messages = {}, confirms = {}, details = {} }
F.drive = { mounted = true, reachable = false, mountStatus = 1, mounts = '' }
F.commands, F.sleeps, F.prefs, F.prefWrites = {}, {}, {}, {}
local prefs = setmetatable({}, {
    __index = F.prefs,
    __newindex = function(_, key, value)
        F.prefWrites[#F.prefWrites + 1] = { key = key, value = value }
        F.prefs[key] = value
    end,
})
local function execute(command)
    assert(not inWrite, 'execute inside write access')
    F.commands[#F.commands + 1] = command
    if command:find("'/sbin/mount'", 1, true) then
        local path = assert(command:match(" > '([^']+)'$"))
        local out = assert(io.open(path, 'wb'))
        assert(out:write(F.drive.mounts))
        assert(out:close())
        return 0
    elseif command:find("'/usr/bin/nc'", 1, true) == 1 then
        return F.drive.reachable and 0 or 1
    elseif command:find("'/usr/bin/osascript'", 1, true) == 1 then
        F.drive.mountRequested = true
        return F.drive.mountStatus
    elseif command:find("'/bin/mv'", 1, true) == 1 then
        return F.failRename and 1 or os.execute(command)
    end
    error('fake: unknown command ' .. command)
end

local function progressScope()
    return { setCancelable = function() end, setCaption = function() end,
             setPortionComplete = function() end, isCanceled = function() return false end,
             done = function() end }
end

local modules = {
    LrApplication = { activeCatalog = function() return catalog end },
    LrApplicationView = {
        getCurrentModuleName = function() return F.module end,
        switchToModule = function(name) F.module = name end,
    },
    LrSelection = { selectNone = function() catalog.selection = {} end },
    LrDevelopController = { setAutoTone = function()
        assert(not inWrite and F.module == 'develop' and #catalog.selection == 1)
        local photo = catalog:getTargetPhoto()
        F.autoCalls[#F.autoCalls + 1] = photo
        assert(photo.virtual, 'Auto must only edit a virtual copy')
        photo.develop.auto = true
    end },
    LrExportSession = function(params)
        assert(not inWrite and #params.photosToExport == 1)
        local photo, settings = params.photosToExport[1], params.exportSettings
        assert(photo.virtual and photo.develop.auto)
        F.exports[#F.exports + 1] = { photo = photo, settings = settings }
        local rendition = { waitForRender = function()
            if photo.master.failExport then return false, 'fake export failure\nTry again.' end
            local path = os.tmpname()
            local file = assert(io.open(path, 'wb'))
            assert(file:write('fake JPEG from ' .. photo.path))
            assert(file:close())
            return true, path
        end }
        return { renditions = function() return ipairs({ rendition }) end }
    end,
    LrDate = {
        currentTime = function() return 0 end,
        timeToUserFormat = function()
            F.stampN = (F.stampN or 0) + 1
            return string.format('20261010-12%02d%02d', math.floor(F.stampN / 60), F.stampN % 60)
        end,
    },
    LrDialogs = {
        message = function(title, msg) F.dialog.messages[#F.dialog.messages + 1] = title .. ': ' .. (msg or '') end,
        showModalProgressDialog = progressScope,
        confirm = function(title, msg, action, cancel)
            F.dialog.confirms[#F.dialog.confirms + 1] = title
            F.dialog.details[#F.dialog.details + 1] = { text = msg, action = action, cancel = cancel }
            if F.dialog.onConfirm then F.dialog.onConfirm() end
            return table.remove(F.dialog.answers, 1) or 'ok'
        end,
    },
    LrTasks = {
        pcall = pcall,
        yield = function() if inWrite then error('yield inside write access') end end,
        execute = execute,
        sleep = function(seconds)
            assert(not inWrite, 'sleep inside write access')
            F.sleeps[#F.sleeps + 1] = seconds
            if F.drive.mountRequested and F.drive.mountDelay then
                F.drive.mountDelay = F.drive.mountDelay - seconds
                if F.drive.mountDelay <= 0 then F.drive.mounted = true end
            end
        end,
    },
    LrFunctionContext = { postAsyncTaskWithContext = function(_, fn) fn({}) end },
    LrProgressScope = progressScope,
    LrFileUtils = {
        exists = function(p)
            if p == F.drive.inbox and not F.drive.mounted then return false end
            local dir = io.open(p .. '/.', 'r')
            if dir then dir:close(); return 'directory' end
            local file = io.open(p, 'r')
            if file then file:close(); return 'file' end
            return false
        end,
        createDirectory = function(p) os.execute('mkdir -p "' .. p .. '"') end,
        delete = function(p) return os.remove(p) ~= nil end,
        chooseUniqueFileName = function(p)
            local current, i = p, 1
            while true do
                local file = io.open(current, 'rb')
                if not file then return current end
                file:close()
                current, i = p .. '-' .. i, i + 1
            end
        end,
        directoryEntries = function(p)
            local paths = {}
            local entries = assert(io.popen("find '" .. p:gsub("'", "'\\''") .. "' -mindepth 1 -maxdepth 1 -print"))
            for path in entries:lines() do paths[#paths + 1] = path end
            entries:close()
            local i = 0
            return function() i = i + 1; return paths[i] end
        end,
        readFile = function(p)
            local file = assert(io.open(p, 'rb'))
            local data = assert(file:read('*a'))
            file:close()
            return data
        end,
        copy = function(from, to)
            local src = assert(io.open(from, 'rb'))
            local dst = assert(io.open(to, 'wb'))
            assert(dst:write(src:read('*a')))
            assert(src:close())
            return dst:close()
        end,
        move = function(from, to)
            if F.failMove then return false, 'fake move failure' end
            return os.rename(from, to)
        end,
    },
    LrPathUtils = {
        parent = function(p) return (p:gsub('/[^/]*$', '')) end,
        child = function(p, c) return p .. '/' .. c end,
        leafName = function(p) return p:match('([^/]+)$') end,
        getStandardFilePath = function(name) assert(name == 'temp'); return '/tmp' end,
    },
    LrPrefs = { prefsForPlugin = function() return prefs end },
    LrUUID = { generateUUID = function()
        local temp = os.tmpname()
        os.remove(temp)
        return temp:match('([^/]+)$')
    end },
}
function import(name) return assert(modules[name], 'fake: no module ' .. name) end
_PLUGIN = { id = 'com.dannywhite.photocull.aicull' }
F.module = 'library'

return F
