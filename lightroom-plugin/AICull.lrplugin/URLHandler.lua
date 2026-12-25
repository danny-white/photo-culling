--[[
  lightroom://com.dannywhite.photocull.aicull/sync?job_id=..&token=..&port=..&catalog=<encoded path>
  An explicit user invocation (the Photo Workflow dashboard button makes the Mac run `open <url>`);
  nothing here runs at startup, polls, or mounts anything. Only `sync` and `mirror` are allowed.
  mirror?..&approve=N runs Mirror Picked once; N approves taking out at most N held photos.
  sync?..&approve=N approves adding at most N NAS originals in this run.
  Without a token it runs the same flow as the Library menu item; with one it runs the same
  check/apply with no dialogs and reports events over HTTP. sync?..&quick=1 looks only at the shoots
  with something new since the last complete sync (a full sync while the automatic sync is off).
]]

local LrFunctionContext = import 'LrFunctionContext'
local LrLogger          = import 'LrLogger'

local Mirror       = require 'Mirror'
local Sync         = require 'Sync'
local RemoteReport = require 'RemoteReport'

local logger = LrLogger('AICull')
logger:enable('logfile')

local ALLOWED_ACTIONS = { sync = true, mirror = true }

local function urlDecode(s)
    s = s:gsub('+', ' ')
    return (s:gsub('%%(%x%x)', function(hex) return string.char(tonumber(hex, 16)) end))
end

-- Returns action, params. Params are url-decoded; the action is lower-cased.
local function parse(url)
    local rest = tostring(url or ''):gsub('#.*$', '')
    local path, query = rest:match('^[%w%+%.%-]+://[^/?]*/?([^?]*)%??(.*)$')
    if not path then return nil, {} end
    local params = {}
    for pair in query:gmatch('[^&]+') do
        local key, value = pair:match('^([^=]*)=?(.*)$')
        if key and key ~= '' then params[urlDecode(key)] = urlDecode(value) end
    end
    return (path:gsub('/+$', ''):lower()), params
end

-- One mirror run for the dashboard: no dialogs, one terminal event back to the agent.
local function mirror(ctx, approve)
    local result = Mirror.run(Sync, { interactive = false, approveRemovals = tonumber(approve) })
    if not result.ok or result.queued then
        RemoteReport.send(ctx, 'failed', { error = Mirror.summary(result) })
        return
    end
    local summary = Mirror.summary(result)
    -- The menu item named in a held summary is not how the dashboard approves it.
    summary = summary:gsub(' Run Mirror Picked now to review%.', '')
    RemoteReport.send(ctx, 'completed', {
        summary = summary, added = result.added, removed = result.removed, held = result.held or 0 })
end

local function handle(url)
    local action, params = parse(url)
    local token = params.token
    if token == '' then token = nil end
    LrFunctionContext.postAsyncTaskWithContext('AICullURL', function(context)
        local ctx = { job_id = params.job_id, token = token, port = RemoteReport.getPort(params.port) }
        if not ALLOWED_ACTIONS[action or ''] then
            logger:warn('ignored unsupported URL action: ' .. tostring(action))
            if token then
                RemoteReport.send(ctx, 'failed', { error = 'Unsupported action: ' .. tostring(action) })
            end
            return
        end
        if action == 'mirror' then
            if token then mirror(ctx, params.approve) end
            return
        end
        if not token then
            Sync.checkAndOffer(context, { interactive = true })
            return
        end
        local catalog = params.catalog
        if catalog == '' then catalog = nil end
        Sync.checkAndOffer(context, { interactive = false, quick = params.quick == '1', remote = {
            job_id = ctx.job_id or '', token = token, port = ctx.port, catalog = catalog, approve = params.approve } })
    end)
end

return { URLHandler = handle, parse = parse }
