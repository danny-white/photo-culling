-- The automatic sync loop (Auto.lua, DAN-486) on the fake SDK. From the repo root:
--   lua5.1 lightroom-plugin/tests/test_auto.lua
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;./lightroom-plugin/tests/?.lua;' .. package.path
local F = require 'fake_lr'
local Auto = require 'Auto'
local Core = require 'CullCore'
local Mirror = require 'Mirror'
local Sync = require 'Sync'
local files = import 'LrFileUtils'
local prefs = import('LrPrefs').prefsForPlugin()

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then passed = passed + 1
    else failed = failed + 1; print(string.format('FAIL %s\n  got:  %q\n  want: %q', name, tostring(got), tostring(want))) end
end
local function write(path, data) local f = assert(io.open(path, 'wb')); f:write(data); f:close() end

local root = F.scratchName()
os.remove(root)
files.createDirectory(root .. '/inbox')
Sync.INBOX, Sync.SYNCED = root .. '/inbox', root .. '/synced.tsv'
Auto.TOKEN_FILE = root .. '/plugin-token'
write(Auto.TOKEN_FILE, 'local-token_1\n')

local DIR = '/Volumes/Passport/Pictures/2026/2026-10-01/'
local a, b = F.photo(DIR .. 'A.ARW'), F.photo(DIR .. 'B.ARW', { pickStatus = 1 })
F.catalog.photos = { a, b }
local smart, picked = F.collection('Smart Picked', { smart = true, photos = { b } }), F.collection('Picked', {})
F.catalog.rootCollections = { smart, picked }
local function decide(row) write(root .. '/inbox/' .. Core.DECISIONS_FILE, Core.DECISIONS_HEADER .. '\n2026-10-01\t' .. row .. '\n') end

-- the agent on this Mac: `answer` is what it says to auto-begin
local answer, asked, events, refuse
F.http.onPost = function(url, body, headers)
    if url:find('/internal/auto-begin', 1, true) then
        asked[#asked + 1] = { url = url, body = body, token = headers[2].value }
        return answer, { status = answer and 200 or 503 }
    end
    events[#events + 1] = body:match('"event":"(%a+)"')
    if events[#events] == refuse then return '', { status = 403 } end
    return '{"ok": true}', { status = 200 }
end
local RUN = '{"ok": true, "run": true, "job_id": "auto-12ab", "token": "Ab_c-9"}'
local function tick(says)
    answer, asked, events = says, {}, {}
    Auto.tick(Sync, Mirror)
    return table.concat(events, ',')
end

-- start-up: nothing but one sleeping task, whatever state Passport and the agent are in (DAN-224) ------
prefs.mirrorAuto = true
F.existsCalls, F.commands, F.asyncTasks, F.sleeps, asked = {}, {}, {}, {}, {}
local writes = F.writes
prefs.mirrorLoop = 'left running by 2.7'
dofile('lightroom-plugin/AICull.lrplugin/Init.lua')
eq('start-up queues one task', #F.asyncTasks, 1)
eq('start-up retires the loop of 2.7', prefs.mirrorLoop, nil)
eq('start-up looks at no file', #F.existsCalls, 0)
eq('start-up runs no command', #F.commands, 0)
eq('start-up asks nobody', #asked, 0)
eq('start-up changes nothing', F.writes, writes)

-- the loop: 60 s, then every five minutes, and the newest one wins -------------------------------------
local first = F.asyncTasks[1]
local ran, tick_ = 0, Auto.tick
Auto.tick = function() ran = ran + 1; if ran == 2 then error('one bad round') end end
F.onSleep = function()
    if #F.sleeps == 11 then eq('nothing in the first 55 s', ran, 0) end
    if #F.sleeps == 13 then eq('first round after 60 s', ran, 1) end
    if #F.sleeps == 73 then eq('second round 5 min later', ran, 2) end
    if #F.sleeps == 133 then eq('a failed round does not end the loop', ran, 3); prefs.autoLoop = 'another' end
end
first()
eq('a newer loop ends this one', #F.sleeps, 133)
F.onSleep = nil
Auto.tick = tick_

-- a round ----------------------------------------------------------------------------------------------
decide('A.ARW\tpick\t4\t')
smart.photos = { a, b }                                  -- what Smart Picked holds once A is picked
eq('allowed: syncs', tick(RUN), 'accepted,ack,progress,completed')
eq('allowed: the cull is on', a.pickStatus, 1)
eq('allowed: then mirrors', #picked.photos, 2)
eq('asks with the agent\'s token', asked[1].token, 'local-token_1')
eq('says which version is running', asked[1].body:find('"version":"' .. Core.VERSION .. '"', 1, true) ~= nil, true)
eq('says which catalog is open', asked[1].body:find(F.catalog.path, 1, true) ~= nil, true)
eq('allowed, nothing waiting', tick(RUN), 'accepted,nothing')

decide('A.ARW\treject\t\t')
picked.photos = {}
eq('another job has Lightroom: no sync', tick('{"ok": true, "run": false, "busy": true, "reason": "import"}'), '')
eq('... and no mirror', #picked.photos, 0)
eq('... the cull waits', a.pickStatus, 1)
eq('paused: no sync', tick('{"ok": true, "run": false, "busy": false, "reason": "paused"}'), '')
eq('... but the mirror has its own setting', #picked.photos, 2)
picked.photos = {}
eq('no agent: no sync', tick(nil), '')
eq('... the cull waits', a.pickStatus, 1)
eq('... the mirror runs as before', #picked.photos, 2)
F.http.fail = true
eq('agent refuses the connection: no sync', tick(RUN), '')
F.http.fail = false
eq('an answer without a job is not a yes', tick('{"ok": true, "run": true}'), '')
eq('switched on', Auto.enabled(), true)
os.remove(Auto.TOKEN_FILE)
picked.photos = {}
eq('switched off, the default', Auto.enabled(), false)
eq('off: no sync', tick(RUN), '')
eq('off: not even asked', #asked, 0)
eq('off: the cull waits', a.pickStatus, 1)
eq('off: the mirror runs as before', #picked.photos, 2)
local flagsAt = prefs.flagsSentAt
prefs.flagsSentAt = nil
tick(RUN)
eq('off: no flags sent', prefs.flagsSentAt, nil)
prefs.flagsSentAt = flagsAt
write(Auto.TOKEN_FILE, 'local-token_1\n')

prefs.mirrorAuto = nil
picked.photos = {}
eq('mirror off: still syncs', tick(RUN), 'accepted,ack,progress,completed')
eq('mirror off: culls land', a.pickStatus, -1)
eq('mirror off: no mirror', #picked.photos, 0)
prefs.mirrorAuto = true

decide('A.ARW\tpick\t\t')
refuse = 'ack'
eq('the agent gave Lightroom to another job meanwhile: stops there', tick(RUN), 'accepted,ack')
eq('... and applies nothing', a.pickStatus, -1)
refuse = nil
tick(RUN)
eq('... the next round does', a.pickStatus, 1)

-- every flag and rating, now and then: a quick sync only reports the shoots it touched ------------------
local other = F.photo('/Volumes/Passport/Pictures/2025/2025-05-05/Z.ARW', { pickStatus = 1, rating = 5 })
F.catalog.photos = { a, b, other }
local now = import('LrDate').currentTime()
local function reports()
    local n, last = 0, nil
    for path in io.popen('ls "' .. Sync.INBOX .. '/applied/"*'):lines() do
        if path:find('-catalog.tsv', 1, true) then
            local f = io.open(path, 'rb'); local text = f:read('*a'); f:close()
            n = n + 1
            if text:find('2025-05-05\tZ.ARW\t1\t5\tyou\tyou', 1, true) then last = text end
        end
    end
    return n, last
end
prefs.flagsSentAt = now - Auto.FLAGS_EVERY + 60
local before = reports()
tick(RUN)
eq('not due: no flags sent', reports(), before)
prefs.flagsSentAt = now - Auto.FLAGS_EVERY
tick('{"ok": true, "run": false, "busy": true, "reason": "import"}')
eq('due, but another job has Lightroom', reports(), before)
F.drive.inbox, F.drive.mounted = Sync.INBOX, false
tick(RUN)
F.drive.inbox, F.drive.mounted = nil, nil
eq('due, but Passport is away: still due', prefs.flagsSentAt, now - Auto.FLAGS_EVERY)
writes = F.writes
tick(RUN)
local count, text = reports()
eq('due: one report more', count, before + 1)
eq('... with a pick made in Lightroom, in a shoot no sync touched', text ~= nil, true)
eq('... and every photo', select(2, (text or ''):gsub('\n', '')), 4)
eq('... without changing the catalog', F.writes, writes)
tick(RUN)
eq('... then not again', reports(), count)
prefs.flagsSentAt = now + 1e6
tick(RUN)
eq('a clock that was wrong does not stop it for good', reports(), count + 1)

-- Passport away: no dialog, nothing tried, and the agent hears why
F.drive.inbox, F.drive.mounted = Sync.INBOX, false
eq('Passport away: reported', tick(RUN), 'accepted,failed')
F.drive.mounted = true
eq('never a dialog', #F.dialog.messages + #F.dialog.confirms, 0)

prefs.mirrorAuto = true
local tracked = RUN:gsub('{', '{"mirror_tracking":true,', 1)
tick(tracked)
eq('mirror gets a separate grant', #asked, 2)
eq('second grant is for mirror', asked[2].body:find('"kind":"mirror"', 1, true) ~= nil, true)
eq('mirror reports back', events[#events], 'completed')

local info = dofile('lightroom-plugin/AICull.lrplugin/Info.lua')
eq('the running and the installed version are the same number', Core.VERSION,
    string.format('%d.%d.%d', info.VERSION.major, info.VERSION.minor, info.VERSION.revision))

os.execute('rm -rf "' .. root .. '"')
print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
