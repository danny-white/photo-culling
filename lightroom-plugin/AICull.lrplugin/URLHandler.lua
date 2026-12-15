--[[
  lightroom://com.dannywhite.photocull.aicull/sync?job_id=..&token=..&port=..&catalog=<encoded path>
  An explicit user invocation (the Photo Workflow dashboard button makes the Mac run `open <url>`);
  nothing here runs at startup, polls, or mounts anything. Only the action `sync` is allowed.
  Without a token it runs the same flow as the Library menu item; with one it runs the same
  check/apply with no dialogs and reports events over HTTP.
]]

local LrFunctionContext = import 'LrFunctionContext'
local LrLogger          = import 'LrLogger'

local Sync         = require 'Sync'
local RemoteReport = require 'RemoteReport'

local logger = LrLogger('AICull')
logger:enable('logfile')

local ALLOWED_ACTIONS = { sync = true }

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
        if not token then
            Sync.checkAndOffer(context, { interactive = true })
            return
        end
        local catalog = params.catalog
        if catalog == '' then catalog = nil end
        Sync.checkAndOffer(context, { interactive = false, remote = {
            job_id = ctx.job_id or '', token = token, port = ctx.port, catalog = catalog } })
    end)
end

return { URLHandler = handle, parse = parse }
