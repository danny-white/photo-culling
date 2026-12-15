--[[
  Reports remote-sync events to the Mac agent over loopback HTTP (127.0.0.1 only). Used only when
  a sync was started by the lightroom:// URL with a token; the token is sent as a header and is
  never logged.
]]

local LrHttp   = import 'LrHttp'
local LrLogger = import 'LrLogger'
local LrTasks  = import 'LrTasks'

local JsonEncode = require 'JsonEncode'

local logger = LrLogger('AICull')
logger:enable('logfile')

local M = {}
M.DEFAULT_PORT = 18793

-- An integer from 1024 to 65535, else the default.
function M.getPort(value)
    local p = tonumber(value)
    if p and p == math.floor(p) and p >= 1024 and p <= 65535 then return p end
    return M.DEFAULT_PORT
end

-- ctx = { job_id, token, port }. Returns true when the agent answered 2xx. Never raises.
function M.send(ctx, event, payload)
    if not ctx or not ctx.token or ctx.token == '' then return true end
    local body = {}
    for k, v in pairs(payload or {}) do body[k] = v end
    body.event = event
    body.job_id = ctx.job_id or ''

    local url = string.format('http://127.0.0.1:%d/internal/plugin-event', M.getPort(ctx.port))
    local headers = {
        { field = 'Content-Type', value = 'application/json' },
        { field = 'X-Plugin-Token', value = tostring(ctx.token) },
    }
    local ok, response, respHeaders = LrTasks.pcall(function()
        return LrHttp.post(url, JsonEncode.encode(body), headers, 'POST', 10)
    end)
    if not ok then
        logger:error('remote event ' .. tostring(event) .. ' failed: ' .. tostring(response))
        return false
    end
    local status = respHeaders and tonumber(respHeaders.status) or 0
    if status < 200 or status >= 300 then
        logger:warn(string.format('remote event %s answered HTTP %s', tostring(event), tostring(status)))
        return false
    end
    return true
end

return M
