-- AI Cull Sync checks Passport once after Lightroom opens the catalog.

local LrFunctionContext = import 'LrFunctionContext'
local LrTasks           = import 'LrTasks'

local Sync = require 'Sync'

LrFunctionContext.postAsyncTaskWithContext('AICullLaunchOffer', function(context)
    LrTasks.sleep(Sync.LAUNCH_DELAY)
    Sync.checkAndOffer(context, { interactive = false })
end)
