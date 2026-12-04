--[[
  AI Cull Sync 2.5.0 for Lightroom Classic.
  Offers waiting Culling Bay data at launch and from the Library menu.
  The catalog's hidden fields track the metadata the plug-in writes.
]]
return {
    LrSdkVersion        = 12.0,
    LrSdkMinimumVersion = 6.0,
    LrToolkitIdentifier = 'com.dannywhite.photocull.aicull',
    LrPluginName        = 'AI Cull Sync',
    LrMetadataProvider  = 'AICullMetadata.lua',
    LrInitPlugin        = 'Startup.lua',     -- checks for waiting data when Lightroom starts
    LrForceInitPlugin   = true,              -- ...which needs the plugin loaded at launch, not on first use
    LrLibraryMenuItems  = {
        {
            title = 'Sync with Culling Bay…',
            file  = 'SyncAICull.lua',
        },
        {
            title = 'AI Semantic Search…',
            file  = 'SemanticSearch.lua',
        },
    },
    VERSION = { major = 2, minor = 5, revision = 0 },
}
