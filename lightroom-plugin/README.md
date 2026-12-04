# AI Cull Sync 2.5.0 for Lightroom Classic

Syncs AI captions and keywords, phone culls, and named people from Culling Bay. It also makes
requested JPEGs with Lightroom Classic's Auto.
At launch, Lightroom offers the work that applies to the open catalog. **Library →
Plug-in Extras → Sync with Culling Bay…** runs the same check on demand.
The plug-in tracks the metadata it writes in [hidden catalog fields](AICull.lrplugin/AICullMetadata.lua).

| Field | Owner |
|---|---|
| color label | **you** — the plugin never sets one (v2.2: you stripped them all on 2026-10-11); `photo_cull` exports none |
| `Stars-N`, `Cull-*`, `Scene-*`, tag keywords | **AI** — set by this plugin |
| Caption: the AI sentence | **AI** — replaced only while it is exactly what the plugin wrote |
| Caption: a first line `Burst reject · kept DSC05015` | **phone** — added and removed by the plugin |
| Caption: anything else | **you** — never touched |
| `People > <name>` keywords | **Culling Bay** — added for the people you named; removed only when Culling Bay no longer has that person in the photo, and only if this plugin added it |
| any other keyword, under `People` or not | **you** — never removed |
| pick / reject flag | **you**, then the phone — set only on unflagged photos, or ones the plugin flagged itself |
| star rating | **you**, then the phone — the phone's stars land only on unrated photos |

Rows match by **shoot folder name and file name**. Sony can reuse the same file name in
different shoots.

## Install and connect Passport

1. Copy `AICull.lrplugin` to your Mac. In Lightroom Classic, choose **File → Plug-in Manager →
   Add** and select the folder.
2. To upgrade, quit Lightroom, replace the folder's contents, then reopen it. If Lightroom asks
   to update the catalog for the plug-in's hidden fields, accept the update.
3. Connect Passport once in Finder with **Go → Connect to Server**. Run **Sync with Culling Bay…**
   while `/Volumes/Passport/AICullInbox` is available so the plug-in can learn the address.
   It stores the SMB address without a username or password. Later, it checks that the saved
   host is reachable before trying to mount Passport.

The PC's [ingest watcher](../ops/watch_ingest.sh) adds AI rows to `pending.tsv` through the
read-write inbox mount. Culling Bay writes `cull-decisions.tsv`, `people.tsv`, and Lightroom Auto
requests there.

## Sync

- Lightroom checks once at launch. It stays quiet when Passport is unavailable or the open
  catalog has nothing to apply. It checks again when you choose **Sync with Culling Bay…**,
  which also reports an unavailable inbox, an empty queue, or skipped files.
- One question counts the waiting phone culls, AI data, People changes, caption repairs, and
  Lightroom Auto JPEGs. **Apply** runs the waiting work. **Not now** leaves it waiting.
- After a complete sync, the plug-in writes the whole catalog's flags and ratings to
  `applied/<time>-catalog.tsv`. The receipt, when needed, records phone outcomes and any
  captions left as yours. When People keywords change, the receipt includes a People summary.
- The plug-in archives `pending.tsv` and `cull-decisions.tsv` under `applied/`. AI rows whose
  photos are missing from Lightroom go into `pending-waiting.tsv`. The next check reads both
  AI files, with `pending.tsv` taking precedence for duplicate rows. Unmatched phone culls
  still appear as `missing` in the receipt.
- Files with the wrong header or malformed AI rows are skipped. Their names appear in the
  question or in the menu's status message.

## Lightroom Auto JPEGs

Each request lives in `lr-auto/<id>/` under the inbox. On **Apply**, the plug-in matches each
row to a master photo, makes a virtual copy with its current edits, applies Lightroom's Auto
in Develop, and puts the copy in **Culling Bay · Lightroom Auto**. It restores the Lightroom
view after the batch. You can find the copies in that collection and delete them from the
catalog when you are done.

The plug-in puts sRGB JPEGs in the request folder, at quality 90 and up to 3000 px on the long
edge or at full size. The request can ask Lightroom to remove GPS metadata. `done.tsv` lists
the JPEG name, `missing`, or a failure reason for each row. The server makes JPEGs available
after `done.tsv` is in place. See the [API contract](../review/API.md#lightroom-auto-exports) and
[Mac checklist](TESTING.md#25-lightroom-auto).

### SDK notes

Adobe ships the API Reference with the Lightroom Classic SDK. The class links below point to a
web mirror of the reference. The Mac checklist verifies the runtime behavior in Danny's version.
[Adobe SDK download](https://developer.adobe.com/lightroom-classic/)

- The existing async launch and menu tasks run via `LrFunctionContext.postAsyncTaskWithContext`.
  The export uses `LrTasks.pcall` for row failures and `LrTasks.yield` after selection and module
  changes. [LrFunctionContext](https://lrc.mcor.dev/modules/LrFunctionContext.html),
  [LrTasks](https://lrc.mcor.dev/modules/LrTasks.html)
- `LrApplication.activeCatalog`, `getAllPhotos` and `batchGetRawMetadata` find the catalog
  originals. `getTargetPhoto`, `getTargetPhotos`, and `setSelectedPhotos` control and verify
  the selection. `createVirtualCopies(copyName)` acts on that selection in an async task and
  returns the copies. `getRawMetadata` checks the master and looks up copies for retries.
  `getFormattedMetadata('copyName')` identifies a copy from the same request.
  [LrApplication](https://lrc.mcor.dev/modules/LrApplication.html),
  [LrCatalog](https://lrc.mcor.dev/modules/LrCatalog.html), [LrPhoto](https://lrc.mcor.dev/modules/LrPhoto.html)
- `getActiveSources`, `setActiveSources`, `getCurrentViewFilter`, and `setViewFilter` switch to
  All Photographs and restore the prior source and filter. `LrSelection.selectNone` restores an
  empty selection. `LrApplicationView.getCurrentModuleName` and `switchToModule` manage the module.
  `LrDevelopController.setAutoTone()` acts on the current photo in Develop. The plug-in checks
  that the virtual copy is the sole selection before calling it. `LrDialogs.showModalProgressDialog`
  holds off user selection changes during export and provides a Cancel button.
  [LrCatalog](https://lrc.mcor.dev/modules/LrCatalog.html), [LrSelection](https://lrc.mcor.dev/modules/LrSelection.html),
  [LrApplicationView](https://lrc.mcor.dev/modules/LrApplicationView.html),
  [LrDevelopController](https://lrc.mcor.dev/modules/LrDevelopController.html),
  [LrDialogs](https://lrc.mcor.dev/modules/LrDialogs.html)
- `withWriteAccessDo`, `createCollection`, and `addPhotos` collect the copies.
  [LrCatalog](https://lrc.mcor.dev/modules/LrCatalog.html), [LrCollection](https://lrc.mcor.dev/modules/LrCollection.html)
- `LrExportSession`, `renditions`, and `waitForRender` render one copy at a time. Adobe documents
  `LR_format`, `LR_export_colorSpace`, `LR_jpeg_quality`, `LR_size_resizeType=longEdge` with
  `LR_size_maxHeight`, `LR_removeLocationMetadata`, and `LR_tokens` for naming. The render goes
  to `tempFolder` and the plug-in copies it into the request folder under its final name.
  [LrExportSession](https://lrc.mcor.dev/modules/LrExportSession.html),
  [LrExportRendition](https://lrc.mcor.dev/modules/LrExportRendition.html),
  [Adobe's export settings guide](https://ioconsolerykerprodcdn.azureedge.net/static/installers/lr/sdk/2022/cross_platform/v13/doc/Lightroom%20Classic%20SDK%20Guide_1655133965.pdf#page=61)
- `LrPathUtils.child` and `leafName` handle paths. `LrFileUtils.directoryEntries`, `exists`,
  `readFile`, `copy`, `delete`, `chooseUniqueFileName`, and `move` handle inbox files and publish
  `done.tsv` with a same-folder move. `setCaption`, `setPortionComplete`, `isCanceled`, and `done`
  update and close the progress scope. [LrPathUtils](https://lrc.mcor.dev/modules/LrPathUtils.html),
  [LrFileUtils](https://lrc.mcor.dev/modules/LrFileUtils.html),
  [LrProgressScope](https://lrc.mcor.dev/modules/LrProgressScope.html)

The fallback to test on the Mac is a preset made in Lightroom with just **Auto Settings**
checked. Apply it to virtual copies with `photo:applyDevelopPreset` inside a write gate and
compare the result with the Develop button. `preset:getSetting()` can inspect the preset.
`LrApplication.addDevelopPresetForPlugin` accepts a settings table for hidden presets. The
reference lists experimental fields such as `AutoTonality`. Whether that key, `AutoTone`, or
`AutoSettings` invokes today's Auto is unconfirmed. `photo:applyDevelopSettings` can resolve
Auto synchronously with `optFlattenAutoNow=true` and also needs the correct settings key.
[LrApplication](https://lrc.mcor.dev/modules/LrApplication.html),
[LrDevelopPreset](https://lrc.mcor.dev/modules/LrDevelopPreset.html), [LrPhoto](https://lrc.mcor.dev/modules/LrPhoto.html)

## People keywords

When you name someone in Culling Bay, the server writes `people.tsv` into the inbox (about 10
seconds after the last change): one row per photo that has ever had a named person, with the
names in it. The sync turns each name into a keyword under a top-level **`People`** keyword
(`People > Alex`): `People` is not included on export, each name is, so a name exports as plain
`Alex`. Per photo it:

- **adds** the names the photo doesn't hold;
- **removes** a name only if this plugin added it earlier (the hidden `peopleSet` field records
  the names it set) and Culling Bay no longer has that person in the photo;
- **leaves other keywords alone**: a keyword you added by hand, under `People` or anywhere else,
  is never removed. If you add `People > Alex` by hand to a photo Culling Bay also names Alex, the
  plug-in tracks that name from then on.

A photo whose last person was taken off keeps a row with no names, so its keyword comes off; a
person renamed in Culling Bay (`Alex` → `Alexander`) gets the new keyword and loses the old one
from the photos (the old keyword stays in the keyword list with no photos).

`people.tsv` stays in the inbox because it describes the current names. A photo counts as
waiting when its names differ from the names the plug-in last set. If the exact file is absent,
the plug-in uses a single catalog photo in the same folder with the same base name, ignoring
case, provided that photo has no row of its own. This covers a JPG row when only its RAW twin
is in Lightroom.

If you remove a wanted keyword by hand, the next approved sync can restore it. That removal
alone does not trigger an offer.

### Caption rules

| Caption now | What the plugin does |
|---|---|
| Empty | Writes the note line (if any), then the AI sentence |
| The AI sentence it last wrote, alone or inside your own text | Replaces just that sentence |
| The AI sentence, edited by you | Leaves it, marks the caption yours, lists it once in the receipt |
| Untracked caption equal to the incoming AI text | Adopts it as the AI's |
| Any other untracked caption | Keeps it as yours and records it in the receipt |

A caption that became yours gets AI text again only if you clear it. When your own flag wins over
a phone reject, the burst note and the `Cull › Burst reject` keyword stay off that photo too. A
smart collection, **Burst rejects, similar kept**, gathers rejects that carry the keyword.

### Repair captions from the 29 Nov sync

On the PC, export the AI sentences to a local file. Add `--folder DIR` to limit the export.

```bash
./venv/bin/python photo_cull.py export --db trial_out/trial.db --caption-repair caption-repair.tsv
```

Place `caption-repair.tsv` in the inbox. The sync question counts matching catalog photos whose
hidden AI caption still contains a tab from the bad sync. **Apply** restores the AI sentence
where the junk can be identified, keeping your text and any burst note. The receipt records
`caption_repaired` or `caption_repair_left`. A caption left as yours has its junk tracking cleared.
The summary counts photos that still need an AI sentence, and the file moves to `applied/`
after a completed sync. An AI sentence already waiting in `pending.tsv` or `pending-waiting.tsv`
can also repair a caption and takes precedence over the one-off file.

**Photos a later 2.3 sync skipped.** Two syncs after the bad run (29 Nov 17:25, 287 photos, and
1 Dec 18:42, 235 photos) took the junk for your edit and replaced the tab marker with `[yours]`,
so the rule above can't see them. Both are repaired with the same flag. Flag their rows with a fourth field,
`yours-1dec`: the photos that are `caption_left` in `applied/20261129-172559-receipt.tsv` or
`applied/20261201-184254-receipt.tsv`, were in the bad 29 Nov input, and aren't listed in its receipt. A flagged photo is repaired only while
its caption is still just the leftover junk (`you`, `phone`, `you you`, or empty), so anything you
wrote stays.

### Testing

The rules live in [`CullCore.lua`](AICull.lrplugin/CullCore.lua), which has no Lightroom imports;
the sync is [`Sync.lua`](AICull.lrplugin/Sync.lua), run by the menu item
([`SyncAICull.lua`](AICull.lrplugin/SyncAICull.lua)) and the launch offer
([`Startup.lua`](AICull.lrplugin/Startup.lua)).
Lightroom runs Lua 5.1, and so do the tests:

```bash
lua5.1 lightroom-plugin/tests/test_cullcore.lua   # the rules
lua5.1 lightroom-plugin/tests/test_sync.lua       # the menu sync and the launch offer, on a fake SDK
```

[`TESTING.md`](TESTING.md) has the Mac checklists for Lightroom and Passport.
`review/tests/test_lr_auto.py` and `review/tests/test_round_trip.py` exercise the server-to-plug-in
round trips on the fake SDK.

## AI Semantic Search

**Library → Plug-in Extras → AI Semantic Search…** — type a description ("dog running on the
beach"), and it finds photos by *meaning*, not filename/keyword matching. Under the hood: the
Linux box embeds every photo's AI caption/tags/scene into a vector (`photo_cull.py embed`), and
this command sends your query to `review/server.py`'s `/api/semantic_search`, which embeds it the
same way and does a cosine-similarity nearest-neighbor search.

Results land in a collection named **AI Search Results**, ranked best match first — if it doesn't
look ranked, right-click the grid → **Sort → Custom Order**.

This is a new code path: it talks to the review server over **HTTP**, not the SMB-mounted TSV
files the sync command uses. It tries the Linux box's LAN address first, then falls back to
Tailscale — both addresses are hardcoded near the top of `SemanticSearch.lua`
(`LAN_URL`/`TAILSCALE_URL`); if the box's LAN IP ever changes, update it there. It also needs
`review/server.py` actually running and reachable — if you get "Could not reach the search
server," check that first.

## Troubleshooting

- If a photo has no matching row, check that the file name and its parent folder name match
  the inbox data. The plug-in uses the photo's path in the catalog.
- If Passport is unavailable, reconnect it in Finder and run **Sync with Culling Bay…** to
  refresh the saved address.
