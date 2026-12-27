--[[
  The automatic part (DAN-486): every five minutes while Lightroom is open, apply what Culling Bay has
  sent and import finished merges, then mirror Smart Picked to Picked.

  Before each sync it asks the Photo Workflow agent on this Mac (127.0.0.1), which knows whether an SD
  import, a publish or another sync is running and whether Danny has paused this. No agent, no sync: the
  plug-in never decides by itself. The agent then holds other jobs back until this one reports its end.

  Off by default (DAN-486): the agent only writes its token file while the automatic sync is switched on
  there. Without that file this loop runs the Picked mirror, if that is on, and nothing else.

  The loop is one async task that sleeps first, so Lightroom's start-up is never held up, and nothing
  here touches Passport before Sync has checked that it is mounted and answering. It never opens a dialog.
]]

local LrApplication     = import 'LrApplication'
local LrDate            = import 'LrDate'
local LrFileUtils       = import 'LrFileUtils'
local LrFunctionContext = import 'LrFunctionContext'
local LrHttp            = import 'LrHttp'
local LrLogger          = import 'LrLogger'
local LrPathUtils       = import 'LrPathUtils'
local LrPrefs           = import 'LrPrefs'
local LrTasks           = import 'LrTasks'

local Core         = require 'CullCore'
local JsonEncode   = require 'JsonEncode'
local RemoteReport = require 'RemoteReport'

local logger = LrLogger('AICull')
logger:enable('logfile')

local M = {}
M.FIRST_WAIT = 60            -- seconds: Lightroom is still opening when the plug-in loads
M.INTERVAL = 300
M.FLAGS_EVERY = 6 * 3600
M.PORT = RemoteReport.DEFAULT_PORT

-- The agent writes this file for its own user only; sending it back shows we are not a web page.
local function agentToken()
    local path = M.TOKEN_FILE or LrPathUtils.child(LrPathUtils.getStandardFilePath('home'),
        'Library/Application Support/photo-workflow-agent/plugin-token')
    if LrFileUtils.exists(path) ~= 'file' then return nil end
    local file = io.open(path, 'rb')
    if not file then return nil end
    local token = file:read('*a')
    file:close()
    return token and token:match('^%s*([%w_%-]+)%s*$')
end

-- Whether the automatic sync is switched on, as the agent on this Mac has it.
function M.enabled()
    return agentToken() ~= nil
end

-- Ask to run. Returns { run = true, job_id, token }, { run = false, busy = boolean }, or nil when no
-- agent answered.
function M.ask(kind)
    local token = agentToken()
    if not token then return nil end
    local ok, response, headers = LrTasks.pcall(function()
        return LrHttp.post(string.format('http://127.0.0.1:%d/internal/auto-begin', M.PORT),
            JsonEncode.encode({ kind = kind, version = Core.VERSION, catalog_path = LrApplication.activeCatalog():getPath() }),
            { { field = 'Content-Type', value = 'application/json' }, { field = 'X-Plugin-Token', value = token } },
            'POST', 10)
    end)
    if not ok or type(response) ~= 'string' or not headers or tonumber(headers.status) ~= 200 then return nil end
    local track = response:find('"mirror_tracking":%s*true') ~= nil
    if response:find('"run":%s*true') then
        local job, jobToken = response:match('"job_id":%s*"([%w_%-]+)"'), response:match('"token":%s*"([%w_%-]+)"')
        if job and jobToken then return { run = true, job_id = job, token = jobToken, track = track } end
        return nil
    end
    return { run = false, track = track, busy = response:find('"busy":%s*true') ~= nil }
end

-- A quick sync reports only the shoots it touched. So that what Danny flags in Lightroom itself still
-- reaches Culling Bay, every flag and rating goes along every few hours.
function M.sendFlags(Sync)
    local prefs, now = LrPrefs.prefsForPlugin(), LrDate.currentTime()
    local last = prefs.flagsSentAt
    if last and now >= last and now - last < M.FLAGS_EVERY then return end
    if Sync.sendFlags() then prefs.flagsSentAt = now end
end

-- One round. The mirror comes second so that new picks are in it, keeps its own on/off setting, and
-- waits with everything else while another job has Lightroom.
function M.tick(Sync, Mirror)
    local answer = M.ask()
    if answer and answer.run then
        LrFunctionContext.callWithContext('AICullAuto', function(context)
            Sync.checkAndOffer(context, { interactive = false, quick = true, auto = true,
                remote = { job_id = answer.job_id, token = answer.token, port = M.PORT } })
        end)
        M.sendFlags(Sync)
    end
    if LrPrefs.prefsForPlugin().mirrorAuto and not (answer and answer.busy) then
        -- With the new agent, take the job lock again after the cull and report this separate task.
        if answer and answer.track then
            local grant = M.ask('mirror')
            if not (grant and grant.run) then return end
            local ok, result = LrTasks.pcall(function() return Mirror.run(Sync, { interactive = false }) end)
            local event = ok and result.ok and not result.queued and 'completed' or 'failed'
            local summary = ok and Mirror.summary(result) or tostring(result)
            LrHttp.post(string.format('http://127.0.0.1:%d/internal/plugin-event', M.PORT),
                JsonEncode.encode({ event = event, job_id = grant.job_id, summary = summary }),
                { { field = 'Content-Type', value = 'application/json' },
                  { field = 'X-Plugin-Token', value = grant.token } }, 'POST', 10)
        else
            Mirror.run(Sync, { interactive = false })
        end
    end
end

-- Starts the loop and returns at once. The newest loop wins, so a plug-in reload never leaves two.
function M.startLoop(Sync, Mirror)
    local prefs = LrPrefs.prefsForPlugin()
    local id = tostring(LrDate.currentTime()) .. '-' .. tostring(math.random(1, 1e9))
    prefs.autoLoop = id
    prefs.mirrorLoop = nil       -- ends the mirror's own loop of 2.7, if a reload left it running
    LrTasks.startAsyncTask(function()
        local total = M.FIRST_WAIT
        while prefs.autoLoop == id do
            local waited = 0
            while waited < total and prefs.autoLoop == id do
                LrTasks.sleep(5)
                waited = waited + 5
            end
            total = M.INTERVAL
            if prefs.autoLoop == id then
                local ok, err = LrTasks.pcall(M.tick, Sync, Mirror)
                if not ok then logger:error('automatic sync: ' .. tostring(err)) end
            end
        end
    end)
end

return M
