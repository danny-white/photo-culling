--[[
  AI Cull Sync 2.6.1 for Lightroom Classic.
  Syncs waiting Culling Bay data on demand from the Library menu (no launch hook or auto-mount).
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
    VERSION = { major = 2, minor = 6, revision = 1 },
}
