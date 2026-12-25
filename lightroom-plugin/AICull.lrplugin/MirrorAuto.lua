-- Library > Plug-in Extras > Automatic Picked mirror: turns the periodic mirror on or off. Off by
-- default; the setting is remembered. Auto.lua's loop reads it every round.

local LrDialogs         = import 'LrDialogs'
local LrFunctionContext = import 'LrFunctionContext'
local LrPrefs           = import 'LrPrefs'

local Auto = require 'Auto'

LrFunctionContext.postAsyncTaskWithContext('AICullMirrorAuto', function()
    local prefs = LrPrefs.prefsForPlugin()
    local on = prefs.mirrorAuto and true or false
    local question = on
        and 'Automatic mirror is ON (every ' .. math.floor(Auto.INTERVAL / 60) .. ' min while Lightroom is open).'
        or 'Automatic mirror is OFF.'
    local last = prefs.mirrorLast and ('\n\nLast run: ' .. prefs.mirrorLast:gsub('^%S+ ', '')) or ''
    local answer = LrDialogs.confirm('Automatic Picked mirror', question .. last,
        on and 'Turn off' or 'Turn on', 'Leave as is')
    if answer ~= 'ok' then return end
    prefs.mirrorAuto = not on
end)
