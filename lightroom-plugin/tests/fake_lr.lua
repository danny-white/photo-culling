--[[
  A small fake of the Lightroom SDK, enough to run SyncAICull.lua under plain Lua 5.1. It is
  strict where Lightroom is strict (catalog writes only inside withWriteAccessDo, no nesting, no
  yield while writing), so a script that passes here at least uses the SDK in the right order.
  It cannot prove Lightroom's own behaviour; the scratch-catalog checklist does that.
]]
local F = {}
local idCounter = 0
function F.nextId() idCounter = idCounter + 1; return idCounter end

-- A fresh, unused path for a test's scratch directory or for a temporary file name. Lua 5.1's
-- os.tmpname() has /tmp built in, and a sandbox can mount /tmp read-only, which would stop every
-- script here before it ran; $TMPDIR is the fallback and is unique per process as well.
local scratchCounter = 0
function F.scratchName()
    scratchCounter = scratchCounter + 1
    local ok, name = pcall(os.tmpname)
    if ok and name then return name end
    local tag = tostring(os.time())
    local random = io.open('/dev/urandom', 'rb')
    if random then
        local bytes = random:read(4)
        random:close()
        if bytes then
            for i = 1, #bytes do tag = tag .. bytes:byte(i) end
        end
    end
    return string.format('%s/lua_%s_%d', os.getenv('TMPDIR') or '.', tag, scratchCounter)
end

local inWrite = false
F.writeTimeouts, F.collectionAdds, F.collectionRemoves = {}, 0, 0
F.writes = 0           -- catalog changes made so far, so a test can tell "wrote nothing" from "wrote the same"
F.thumbnails = {}      -- photos asked for a thumbnail, which is how a standard preview gets built
F.keywordReads = 0     -- photos whose keywords were read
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
        path = path, virtual = t.virtual or false, captureTime = t.captureTime, copyName = t.copyName,
        localIdentifier = t.id or (F.nextId and F.nextId() or nil),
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
    if k == 'smartPreviewInfo' then return self.smartPreview or {} end
    if k == 'captureTime' then return self.captureTime end
    -- copyName is a formatted key only; Lightroom answers 'Unknown key: "copyName"' for raw reads
    if k == 'keywords' then       -- an array of LrKeyword, only those on the photo itself
        F.keywordReads = F.keywordReads + 1
        local list = {}
        for _, kw in pairs(self.kwObjs) do list[#list + 1] = kw end
        table.sort(list, function(a, b) return a.full < b.full end)
        return list
    end
    error('fake: unknown raw key ' .. k)
end

function Photo:buildSmartPreview()
    if F.onSmartPreview then return F.onSmartPreview(self, inWrite) end
    self.smartPreview = { smartPreviewPath = self.path .. '.smart-preview' }
    return 'created'
end
function Photo:requestJpegThumbnail(width, height, callback)
    assert(not inWrite, 'requestJpegThumbnail inside write access')
    F.thumbnails[#F.thumbnails + 1] = self
    if F.onThumbnail then return F.onThumbnail(self, callback) end
    callback('jpeg')
    return {}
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
local catalog = { photos = {}, keywords = {}, collections = {} }
function catalog:getAllPhotos()
    F.allPhotoReads = (F.allPhotoReads or 0) + 1
    local snapshot = {}
    for i, photo in ipairs(self.photos) do snapshot[i] = photo end
    return snapshot
end
function catalog:addPhoto(path)
    needWrite('addPhoto')
    if F.onAddPhoto then F.onAddPhoto(path) end
    assert(import('LrFileUtils').exists(path) == 'file', 'fake: file missing during import')
    for _, photo in ipairs(self.photos) do
        assert(photo.path ~= path, 'fake: duplicate import')
    end
    if F.failImport then error('fake: import failed') end
    local photo = F.photo(path)
    self.photos[#self.photos + 1] = photo
    return photo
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
function catalog:withWriteAccessDo(name, fn, timeout)
    if inWrite then error('nested withWriteAccessDo') end
    F.writeTimeouts[#F.writeTimeouts + 1] = timeout or false
    if F.writeBusy and timeout then return 'queued' end
    inWrite = true
    local ok, err = pcall(fn)
    inWrite = false
    if not ok then error(err, 0) end
    return 'executed'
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
-- Collections: F.collection(name, { smart = bool, photos = {...} }); put them in catalog.rootCollections,
-- or inside a set made with F.collectionSet(name, { collections, sets }).
local Collection = {}
Collection.__index = Collection
function F.collection(name, t)
    t = t or {}
    return setmetatable({ name = name, smart = t.smart or false, photos = t.photos or {} }, Collection)
end
function Collection:getName() return self.name end
function Collection:isSmartCollection() return self.smart end
function Collection:getPhotos() return { unpack(self.photos) } end
function Collection:addPhotos(list)
    needWrite('addPhotos')
    assert(not self.smart, 'fake: addPhotos on a smart collection')
    F.collectionAdds = F.collectionAdds + #list
    for _, p in ipairs(list) do self.photos[#self.photos + 1] = p end
end
function Collection:removePhotos(list)
    needWrite('removePhotos')
    assert(not self.smart, 'fake: removePhotos on a smart collection')
    F.collectionRemoves = F.collectionRemoves + #list
    local drop = {}
    for _, p in ipairs(list) do drop[p] = true end
    local keep = {}
    for _, p in ipairs(self.photos) do if not drop[p] then keep[#keep + 1] = p end end
    self.photos = keep
end
local Set = {}
Set.__index = Set
function F.collectionSet(name, t)
    t = t or {}
    return setmetatable({ name = name, collections = t.collections or {}, sets = t.sets or {} }, Set)
end
function Set:getChildCollections() return self.collections end
function Set:getChildCollectionSets() return self.sets end
catalog.rootCollections, catalog.rootSets = {}, {}
function catalog:getChildCollections() return self.rootCollections end
function catalog:getChildCollectionSets() return self.rootSets end
catalog.path = '/Users/test/Lightroom/Test.lrcat'
function catalog:getPath() return self.path end
F.catalog = catalog

-- the rest of the SDK ----------------------------------------------------------------------
F.dialog = { answers = {}, messages = {}, confirms = {}, details = {} }
F.drive = { mounted = true, reachable = false, mountStatus = 1, mounts = '' }
F.http = { posts = {}, status = 200, fail = false }   -- LrHttp.post calls: { url, body, headers, method, timeout }
F.logs = {}                                           -- every LrLogger line
F.asyncTasks = {}
F.commands, F.sleeps, F.prefs, F.prefWrites, F.existsCalls = {}, {}, {}, {}, {}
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

local modules = {
    LrApplication = { activeCatalog = function() return catalog end },
    LrStringUtils = { lower = string.lower },
    LrDate = {
        currentTime = function() return F.now or 0 end,
        timeToUserFormat = function(t, fmt)
            if fmt == '%Y-%m-%dT%H:%M:%S' then return os.date('!%Y-%m-%dT%H:%M:%S', math.floor(t) + 978307200) end
            F.stampN = (F.stampN or 0) + 1
            return string.format('20261010-12%02d%02d', math.floor(F.stampN / 60), F.stampN % 60)
        end,
    },
    LrDialogs = {
        message = function(title, msg) F.dialog.messages[#F.dialog.messages + 1] = title .. ': ' .. (msg or '') end,
        confirm = function(title, msg, action, cancel)
            F.dialog.confirms[#F.dialog.confirms + 1] = title
            F.dialog.details[#F.dialog.details + 1] = { text = msg, action = action, cancel = cancel }
            if F.dialog.onConfirm then F.dialog.onConfirm() end
            return table.remove(F.dialog.answers, 1) or 'ok'
        end,
    },
    LrTasks = {
        pcall = pcall,
        startAsyncTask = function(fn) F.asyncTasks[#F.asyncTasks + 1] = fn end,
        yield = function()
            assert(not inWrite, 'yield inside write access')
            if F.onYield then F.onYield() end
        end,
        execute = execute,
        sleep = function(seconds)
            assert(not inWrite, 'sleep inside write access')
            F.sleeps[#F.sleeps + 1] = seconds
            if F.onSleep then F.onSleep(#F.sleeps) end
            if F.drive.mountRequested and F.drive.mountDelay then
                F.drive.mountDelay = F.drive.mountDelay - seconds
                if F.drive.mountDelay <= 0 then F.drive.mounted = true end
            end
        end,
    },
    LrHttp = { post = function(url, body, headers, method, timeout)
        assert(not inWrite, 'http inside write access')
        F.http.posts[#F.http.posts + 1] = { url = url, body = body, headers = headers, method = method, timeout = timeout }
        if F.http.fail then error('connection refused') end
        if F.http.onPost then return F.http.onPost(url, body, headers) end
        return '', { status = F.http.status }
    end },
    LrLogger = function()
        local log = { enable = function() end }
        for _, level in ipairs({ 'trace', 'debug', 'info', 'warn', 'error' }) do
            log[level] = function(_, msg) F.logs[#F.logs + 1] = level .. ': ' .. tostring(msg) end
        end
        return log
    end,
    LrFunctionContext = { postAsyncTaskWithContext = function(_, fn) fn({}) end,
                          callWithContext = function(_, fn) return fn({}) end },
    LrProgressScope = setmetatable({}, { __call = function(_, opts)
        return { setCancelable = function() end, setCaption = function() end,
                 setPortionComplete = function() end,
                 isCanceled = function() return F.progressCanceled == true or F.progressCanceled == opts.title end,
                 done = function() end }
    end }),
    LrFileUtils = {
        exists = function(p)
            F.existsCalls[#F.existsCalls + 1] = p
            if p == F.drive.inbox and not F.drive.mounted then return false end
            if F.drive.overrideInbox and p == F.drive.overrideInbox then
                return F.drive.mounted and 'directory' or false
            end
            local dir = io.open(p .. '/.', 'r')
            if dir then dir:close(); return 'directory' end
            local file = io.open(p, 'r')
            if file then file:close(); return 'file' end
            return false
        end,
        createAllDirectories = function(p) os.execute('mkdir -p "' .. p .. '"') end,
        createDirectory = function(p) os.execute('mkdir -p "' .. p .. '"') end,
        move = function(src, dest)
            if F.failMove then return false, 'fake: move failed' end
            if import('LrFileUtils').exists(dest) then return false, 'fake: destination exists' end
            return os.rename(src, dest)
        end,
        delete = function(p) return os.remove(p) ~= nil end,
        recursiveFiles = function(p)
            local h = io.popen('find "' .. p .. '" -type f'); local data = h:read('*a'); h:close()
            return data:gmatch('[^\n]+')
        end,
    },
    LrPathUtils = {
        parent = function(p) return (p:gsub('/[^/]*$', '')) end,
        child = function(p, c) return p .. '/' .. c end,
        leafName = function(p) return p:match('([^/]+)$') end,
        getStandardFilePath = function(name)
            if name == 'home' then          -- never the real one
                F.home = F.home or F.scratchName() .. '-home'
                return F.home
            end
            assert(name == 'temp')
            return os.getenv('TMPDIR') or '/tmp'
        end,
    },
    LrPrefs = { prefsForPlugin = function() return prefs end },
    LrUUID = { generateUUID = function()
        local temp = F.scratchName()
        os.remove(temp)
        return temp:match('([^/]+)$')
    end },
}
function import(name) return assert(modules[name], 'fake: no module ' .. name) end
_PLUGIN = { id = 'com.dannywhite.photocull.aicull' }

return F
