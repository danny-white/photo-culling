--[[
  AI Cull Sync 2.8.0 for Lightroom Classic.
  Syncs waiting Culling Bay data from the Library menu, and by itself every five minutes if that
  is switched on in the Photo Workflow agent on this Mac (Auto.lua; off by default). Never mounts anything and never holds up start-up.
  The catalog's hidden fields track the metadata the plug-in writes.
]]
return {
    LrSdkVersion        = 12.0,
    LrSdkMinimumVersion = 6.0,
    LrToolkitIdentifier = 'com.dannywhite.photocull.aicull',
    LrPluginName        = 'AI Cull Sync',
    LrMetadataProvider  = 'AICullMetadata.lua',
    LrLibraryMenuItems  = {
        {
            title = 'Sync with Culling Bay…',
            file  = 'SyncAICull.lua',
        },
        {
            title = 'AI Semantic Search…',
            file  = 'SemanticSearch.lua',
        },
        {
            title = 'Mirror Picked now…',
            file  = 'MirrorNow.lua',
        },
        {
            title = 'Automatic Picked mirror…',
            file  = 'MirrorAuto.lua',
        },
    },
    LrInitPlugin        = 'Init.lua',
    URLHandler          = 'URLHandler.lua',
    VERSION = { major = 2, minor = 8, revision = 0 },
}
