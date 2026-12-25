-- Runs when the plug-in loads. Only starts an async task that sleeps first, so Lightroom's start-up is
-- never held up and does not depend on Passport or the network (DAN-224, DAN-486).

local Auto = require 'Auto'
local Mirror = require 'Mirror'
local Sync = require 'Sync'

Auto.startLoop(Sync, Mirror)
