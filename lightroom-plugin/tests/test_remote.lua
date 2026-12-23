-- Remote-sync tests (URL handler, RemoteReport, JsonEncode, Sync opts.remote) against the fake SDK.
-- Run from the repo root:
--   lua5.1 lightroom-plugin/tests/test_remote.lua
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Core = require 'CullCore'
local Sync = require 'Sync'
local Json = require 'JsonEncode'
local URL = require 'URLHandler'

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then passed = passed + 1
    else failed = failed + 1; print(string.format('FAIL %s\n  got:  %q\n  want: %q', name, tostring(got), tostring(want))) end
end
local function read(p) local f = io.open(p, 'rb'); if not f then return nil end; local d = f:read('*a'); f:close(); return d end
local function slurp(cmd) local h = io.popen(cmd); local d = h:read('*a'); h:close(); return d end

-- JSON ---------------------------------------------------------------------------------------
eq('json string escapes', Json.encode('a"b\\c\n\t\1'), '"a\\"b\\\\c\\n\\t\\u0001"')
eq('json nested arrays and objects', Json.encode({ a = { 1, 2, { 'x' } }, b = true, c = 1.5, d = {} }),
    '{"a":[1,2,["x"]],"b":true,"c":1.5,"d":[]}')
eq('json nil field omitted', Json.encode({ a = 1, b = nil }), '{"a":1}')

-- URL parsing --------------------------------------------------------------------------------
local action, params = URL.parse('lightroom://com.dannywhite.photocull.aicull/sync?job_id=j%201&token=t0k&port=18800'
    .. '&catalog=%2FUsers%2Fd%2FPictures%2FMy%20Cat%2FA%26B.lrcat')
eq('parse action', action, 'sync')
eq('parse job_id decoded', params.job_id, 'j 1')
eq('parse token', params.token, 't0k')
eq('parse port', params.port, '18800')
eq('parse catalog decoded', params.catalog, '/Users/d/Pictures/My Cat/A&B.lrcat')
eq('parse other action', (URL.parse('lightroom://com.dannywhite.photocull.aicull/wipe?token=x')), 'wipe')

-- kit ----------------------------------------------------------------------------------------
local DIR = '/Volumes/Passport/Pictures/2026/2026-10-01/'
local photos
local function fresh()
    local inbox = F.scratchName(); os.remove(inbox); os.execute('mkdir -p "' .. inbox .. '"')
    Sync.INBOX, F.drive.inbox = inbox, inbox
    for _, name in ipairs({ 'pending.tsv', 'cull-decisions.tsv' }) do
        local src = assert(io.open('lightroom-plugin/tests/kit/run1/' .. name, 'rb'))
        local out = io.open(inbox .. '/' .. name, 'wb'); out:write(src:read('*a')); src:close(); out:close()
    end
    photos = {
        F.photo(DIR .. 'DSC05036.ARW'), F.photo(DIR .. 'DSC05037.ARW'),
        F.photo(DIR .. 'DSC05038.ARW', { pickStatus = 1 }),
        F.photo(DIR .. 'DSC05039.ARW', { caption = 'My own caption.' }),
        F.photo(DIR .. 'DSC05040.ARW', { rating = 2 }),
        F.photo(DIR .. 'DSC05041.ARW'), F.photo(DIR .. 'DSC05042.ARW'),
        F.photo(DIR .. 'DSC05037.ARW', { virtual = true }),
    }
    F.catalog.photos = photos
    F.stampN = nil
    F.dialog.messages, F.dialog.confirms, F.dialog.details, F.dialog.answers = {}, {}, {}, { 'ok' }
    F.http.posts, F.http.fail, F.http.status, F.logs = {}, false, 200, {}
    F.catalog.path = '/Users/test/Lightroom/Test.lrcat'
    return inbox
end
local function state(inbox)
    local out = {}
    for _, p in ipairs(photos) do
        local kws = {}
        for k in pairs(p.keywords) do kws[#kws + 1] = k end
        table.sort(kws)
        out[#out + 1] = table.concat({ p.pickStatus, tostring(p.rating), p.caption, p.props.aiCaption or '',
            table.concat(kws, '|') }, '\t')
    end
    local files = slurp('cd "' .. inbox .. '" && find . -type f | sort')
    for f in files:gmatch('[^\n]+') do out[#out + 1] = f .. '\n' .. (read(inbox .. '/' .. f) or '') end
    return table.concat(out, '\n')
end
local function events()
    local list = {}
    for _, post in ipairs(F.http.posts) do
        list[#list + 1] = { name = post.body:match('"event":"(%w+)"'), body = post.body, post = post }
    end
    return list
end
local function names(list)
    local t = {}
    for i, e in ipairs(list) do t[i] = e.name end
    return table.concat(t, ',')
end
local function num(body, key) return tonumber(body:match('"' .. key .. '":(%-?%d+)')) end
local TOKEN = 'sekret-token-123'
local function remoteURL(extra)
    return 'lightroom://com.dannywhite.photocull.aicull/sync?job_id=job42&token=' .. TOKEN .. '&port=18801'
        .. (extra or '')
end

-- interactive baseline -----------------------------------------------------------------------
local inbox = fresh()
Sync.checkAndOffer({}, { interactive = true })
local interactiveState = state(inbox)
local interactiveMessages = #F.dialog.messages
local interactiveSummary = F.dialog.messages[#F.dialog.messages]
eq('interactive path posts nothing', #F.http.posts, 0)

-- happy path ---------------------------------------------------------------------------------
inbox = fresh()
URL.URLHandler(remoteURL('&catalog=' .. '%2FUsers%2Ftest%2FLightroom%2FTest.lrcat'))
local ev = events()
local seq = names(ev)
eq('event sequence', seq:gsub('progress,', ''):gsub(',progress', ''):gsub('progress', ''), 'accepted,ack,completed')
eq('starts accepted, ack', seq:sub(1, 12), 'accepted,ack')
eq('has a progress event', seq:find('progress', 1, true) ~= nil, true)
eq('completed is last', ev[#ev].name, 'completed')
eq('no dialogs in remote mode', #F.dialog.messages + #F.dialog.confirms, 0)
eq('catalog results equal the interactive run', state(inbox), interactiveState)
local first = ev[1]
eq('url', first.post.url, 'http://127.0.0.1:18801/internal/plugin-event')
eq('method', first.post.method, 'POST')
eq('timeout', first.post.timeout, 10)
eq('content-type header', first.post.headers[1].field .. '=' .. first.post.headers[1].value,
    'Content-Type=application/json')
eq('token header', first.post.headers[2].field .. '=' .. first.post.headers[2].value, 'X-Plugin-Token=' .. TOKEN)
eq('job_id in body', first.body:match('"job_id":"(%w+)"'), 'job42')
eq('accepted catalog_path', first.body:match('"catalog_path":"([^"]*)"'), '/Users/test/Lightroom/Test.lrcat')
local ack = ev[2].body
eq('ack total (targets)', num(ack, 'total'), 8)
eq('ack phone_culls', num(ack, 'phone_culls'), 5)
eq('ack ai_photos', num(ack, 'ai_photos'), 8)
local done = ev[#ev].body
eq('completed total', num(done, 'total'), 8)
eq('completed processed', num(done, 'processed'), 8)
eq('completed changed', num(done, 'changed'), 8)   -- every photo this batch touched really changed
eq('completed phone_applied', num(done, 'phone_applied'), 4)
eq('completed ai_applied', num(done, 'ai_applied'), 8)
eq('completed unmatched_phone_rows', num(done, 'unmatched_phone_rows'), 1)
eq('completed receipt leaf', done:match('"receipt":"([^"]+)"'), '20261010-120001-receipt.tsv')
eq('completed catalog_rows_sent', num(done, 'catalog_rows_sent'), 7)
eq('summary is the dialog text',
    interactiveSummary:match('^AI Cull Sync complete: (.-)\n\n') ~= nil
    and done:find((interactiveSummary:match('^AI Cull Sync complete: (.-)\n\n'):gsub('\n', '\\n')), 1, true) ~= nil, true)
local pg = ev[3].body
eq('progress counts', num(pg, 'processed') .. '/' .. num(pg, 'total'), '8/8')
eq('progress changed', num(pg, 'changed'), 8)
for _, e in ipairs(ev) do
    eq('token not in body', e.body:find(TOKEN, 1, true), nil)
end
for _, line in ipairs(F.logs) do eq('token not logged', line:find(TOKEN, 1, true), nil) end

-- second run -> nothing ----------------------------------------------------------------------
F.http.posts = {}
URL.URLHandler(remoteURL())
ev = events()
eq('second run: accepted, nothing', names(ev), 'accepted,nothing')
eq('nothing message', ev[2].body:match('"message":"([^"]*)"'), 'Nothing is waiting from Culling Bay.')
eq('nothing has skipped list', ev[2].body:find('"skipped_inbox_files":[]', 1, true) ~= nil, true)
eq('second run: still no dialogs', #F.dialog.messages, 0)

-- catalog mismatch ---------------------------------------------------------------------------
inbox = fresh()
local before = state(inbox)
F.existsCalls = {}
URL.URLHandler(remoteURL('&catalog=%2Fother%2FX.lrcat'))
ev = events()
eq('mismatch: only failed', names(ev), 'failed')
eq('mismatch reports open catalog', ev[1].body:match('"catalog_path":"([^"]*)"'), '/Users/test/Lightroom/Test.lrcat')
eq('mismatch reads nothing', #F.existsCalls + #F.commands - #F.commands, 0)
eq('mismatch changes nothing', state(inbox), before)

-- busy ---------------------------------------------------------------------------------------
inbox = fresh()
-- hold the guard by calling the handler from inside a running check: the first event post triggers it
do
    local hooked = false
    local lr = import 'LrHttp'
    local orig = lr.post
    lr.post = function(...)
        if not hooked then
            hooked = true
            lr.post = orig
            URL.URLHandler(remoteURL())          -- re-enter while the first check is running
            lr.post = function(...) return orig(...) end
        end
        return orig(...)
    end
    URL.URLHandler(remoteURL())
    lr.post = orig
end
ev = events()
local sawBusy = false
for _, e in ipairs(ev) do if e.name == 'busy' then sawBusy = true end end
eq('busy event reported', sawBusy, true)
eq('busy: first run still completed', ev[#ev].name, 'completed')

-- unsupported action -------------------------------------------------------------------------
inbox = fresh()
local before2 = state(inbox)
URL.URLHandler('lightroom://com.dannywhite.photocull.aicull/wipe?job_id=j&token=' .. TOKEN)
ev = events()
eq('unsupported action reported failed', names(ev), 'failed')
eq('unsupported action changes nothing', state(inbox), before2)
for _, line in ipairs(F.logs) do eq('token not logged (unsupported)', line:find(TOKEN, 1, true), nil) end
eq('unsupported action logged', #F.logs, 1)
F.http.posts = {}
URL.URLHandler('lightroom://com.dannywhite.photocull.aicull/wipe')
eq('unsupported action without token posts nothing', #F.http.posts, 0)

-- no token runs the interactive flow ---------------------------------------------------------
inbox = fresh()
URL.URLHandler('lightroom://com.dannywhite.photocull.aicull/sync')
eq('no token: confirm dialog shown', #F.dialog.confirms, 1)
eq('no token: nothing posted', #F.http.posts, 0)
eq('no token: same result as menu', state(inbox), interactiveState)

-- inbox unreachable --------------------------------------------------------------------------
inbox = fresh()
F.drive.mounted = false
Sync.INBOX = '/Volumes/Passport/AICullInbox'
F.drive.inbox = Sync.INBOX
URL.URLHandler(remoteURL())
eq('unreachable: accepted then failed', names(events()), 'accepted,failed')
eq('unreachable: no dialog', #F.dialog.messages, 0)
F.drive.mounted = true

-- Lua error -> failed ------------------------------------------------------------------------
inbox = fresh()
local realGet = F.catalog.getAllPhotos
F.catalog.getAllPhotos = function() error('boom') end
URL.URLHandler(remoteURL())
F.catalog.getAllPhotos = realGet
ev = events()
eq('lua error: accepted, failed', names(ev), 'accepted,failed')
eq('lua error carries message', ev[2].body:find('boom', 1, true) ~= nil, true)
eq('lua error shows no dialog', #F.dialog.messages, 0)

-- HTTP failure never breaks the sync ---------------------------------------------------------
inbox = fresh()
F.http.fail = true
URL.URLHandler(remoteURL())
eq('http down: catalog still synced', state(inbox), interactiveState)
F.http.fail = false

-- cancel in Lightroom's progress bar ---------------------------------------------------------
inbox = fresh()
F.progressCanceled = 'Syncing with Culling Bay'
URL.URLHandler(remoteURL())
F.progressCanceled = false
ev = events()
eq('cancel: accepted, ack, failed', names(ev), 'accepted,ack,failed')
eq('cancel message', ev[3].body:find('Canceled in Lightroom after 0 of 8 photos. Already-applied changes were kept; run it again to finish.', 1, true) ~= nil, true)
eq('cancel shows no dialog', #F.dialog.messages, 0)

-- static: still no startup hook ---------------------------------------------------------------
local info = dofile('lightroom-plugin/AICull.lrplugin/Info.lua')
-- DAN-427: the one start-up file is the Picked mirror's loop starter (off unless turned on); it must
-- never touch the inbox or the sync (test_mirror.lua runs it).
eq('Info init is only the mirror starter', info.LrInitPlugin, 'Init.lua')
local init = read('lightroom-plugin/AICull.lrplugin/Init.lua')
eq('Init.lua never reads the inbox or syncs', init:find('checkAndOffer', 1, true) or init:find('INBOX', 1, true), nil)
eq('Info has no LrShutdownPlugin', info.LrShutdownPlugin, nil)
eq('Info URLHandler', info.URLHandler, 'URLHandler.lua')
local src = read('lightroom-plugin/AICull.lrplugin/Info.lua')
eq('Info.lua names only Init.lua as a startup hook', select(2, src:gsub('LrInitPlugin', '')), 1)

print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
