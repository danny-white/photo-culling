-- Library > Plug-in Extras > Sync with Culling Bay… checks the Passport inbox.

local LrFunctionContext = import 'LrFunctionContext'

local Sync = require 'Sync'

LrFunctionContext.postAsyncTaskWithContext('AICullSync', function(context)
    Sync.checkAndOffer(context, { interactive = true })
end)
