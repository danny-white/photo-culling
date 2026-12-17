-- Runs when the plug-in loads. Starts nothing unless the automatic Picked mirror was turned on, and
-- even then only schedules an async task, so Lightroom's start-up is never held up. Cull import stays
-- manual (DAN-224).

local Mirror = require 'Mirror'
local Sync = require 'Sync'

Mirror.startLoop(Sync)
