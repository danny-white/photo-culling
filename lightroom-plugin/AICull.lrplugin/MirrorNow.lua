-- Library > Plug-in Extras > Mirror Picked now: Smart Picked -> Picked, once, on request.

local LrDialogs         = import 'LrDialogs'
local LrFunctionContext = import 'LrFunctionContext'

local Mirror = require 'Mirror'
local Sync = require 'Sync'

LrFunctionContext.postAsyncTaskWithContext('AICullMirror', function()
    local result, indexed, why = Mirror.run(Sync, { interactive = true })
    local text = Mirror.summary(result)
    if result.ok and not indexed then
        text = text .. '\n\nCulling Bay was not told (' .. tostring(why) .. ').'
    end
    LrDialogs.message('Mirror Picked', text)
end)
